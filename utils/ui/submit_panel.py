"""「提交」标签页：原 html/wikitext-editor.html 的 PyQt5 版。

左编辑框 / 右预览（QtWebEngine，照原来那套「headhtml 骨架 + 站点 CSS + 本地封面替换」拼文档），
预览走 utils/wiki_api.parse_wikitext（匿名可用），提交走 utils/submit_editor.SubmitApi
——两边都是纯 Python，和 html 版共用同一份实现。

原来窗口右下角那几张通知卡片改成状态栏 + 完成弹窗：提交成功给结果汇总与
「在浏览器中打开条目」，失败保持在界面上可直接改了重试。
"""
import json
import logging
import os
import re
import tempfile
import webbrowser
from html import escape as html_escape, unescape as html_unescape
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin, urlsplit

from PyQt5 import QtCore, QtGui, QtWidgets

from utils import page_rename, preview_shim
from utils.ui import theme, widgets
from utils.ui.workers import CallbackRelay, FunctionWorker

# 预览用：把「尚未上传」的封面换成本地图片（Python 侧给不了 DOM，交给页面里的 JS 做）
PREVIEW_JS = """
(function (covers) {
  if (!covers || !covers.length) return false;
  function normalize(name) {
    return String(name == null ? '' : name).replace(/^File:/i, '')
      .replace(/_/g, ' ').trim().toLowerCase();
  }
  function replace(cover) {
    if (!cover || !cover.data || !cover.name) return 0;
    var wanted = normalize(cover.name);
    var replaced = 0;
    Array.prototype.forEach.call(document.querySelectorAll('span[typeof~="mw:File"]'),
      function (span) {
        var link = span.querySelector('a[title]');
        if (!link) return;
        if (normalize(link.getAttribute('title')) !== wanted) return;
        var media = span.querySelector('[data-width]');
        var img = document.createElement('img');
        img.setAttribute('src', cover.data);
        img.setAttribute('alt', cover.name);
        if (media && media.getAttribute('data-width')) {
          img.setAttribute('width', media.getAttribute('data-width'));
        }
        span.parentNode.replaceChild(img, span);
        replaced += 1;
      });
    Array.prototype.forEach.call(document.querySelectorAll('img[src]'), function (img) {
      var src = img.getAttribute('src') || '';
      if (src.indexOf('data:') === 0) return;
      var decoded;
      try { decoded = decodeURIComponent(src); } catch (e) { decoded = src; }
      if (normalize(decoded.replace(/^.*\\//, '')).indexOf(wanted) === -1 &&
          decoded.indexOf(encodeURIComponent(cover.name)) === -1) return;
      img.setAttribute('src', cover.data);
      replaced += 1;
    });
    return replaced;
  }
  var total = 0;
  covers.forEach(function (cover) { total += replace(cover); });
  return total > 0;
})(%s);
"""

_SCRIPT_RE = re.compile(r"<script\b([^>]*)>([\s\S]*?)</script\s*>", re.IGNORECASE)
_ATTRIBUTE_RE = re.compile(
    r"""([^\s=/>]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?""")
_SAFE_SCRIPT_ATTRIBUTES = {
    "async", "crossorigin", "defer", "integrity", "nomodule", "referrerpolicy", "type",
}


class WikitextHighlighter(QtGui.QSyntaxHighlighter):
    """在提交编辑器中标示常用 Wikitext 结构。"""

    COMMENT_BLOCK = 1

    def __init__(self, document: QtGui.QTextDocument):
        super().__init__(document)
        self._rules = [
            (re.compile(r"^={1,6}.*?={1,6}\s*$"), self._format("#7a3e9d", bold=True)),
            (re.compile(r"(?<=\{\{)[^|{}\n]+"), self._format("#7a3e9d", bold=True)),
            (re.compile(r"\{\{|\}\}"), self._format("#7a3e9d", bold=True)),
            (re.compile(r"\[\[[^\]\n]*\]\]"), self._format("#3366cc")),
            (re.compile(r"\[(?:https?://)[^\s\]]+(?:\s+[^\]]*)?\]"),
             self._format("#3366cc")),
            (re.compile(r"\|\s*[^|{}\n=]+(?=\s*=)"), self._format("#a14d00")),
            (re.compile(r"</?[A-Za-z][^>\n]*>"), self._format("#14866d")),
        ]
        self._comment_format = self._format("#72777d")

    @staticmethod
    def _format(color: str, bold: bool = False) -> QtGui.QTextCharFormat:
        char_format = QtGui.QTextCharFormat()
        char_format.setForeground(QtGui.QColor(color))
        if bold:
            char_format.setFontWeight(QtGui.QFont.Bold)
        return char_format

    def highlightBlock(self, text: str) -> None:
        for pattern, char_format in self._rules:
            for match in pattern.finditer(text):
                self.setFormat(match.start(), match.end() - match.start(), char_format)

        start = 0 if self.previousBlockState() == self.COMMENT_BLOCK else text.find("<!--")
        while start >= 0:
            end = text.find("-->", start)
            if end < 0:
                self.setFormat(start, len(text) - start, self._comment_format)
                self.setCurrentBlockState(self.COMMENT_BLOCK)
                return
            self.setFormat(start, end + 3 - start, self._comment_format)
            start = text.find("<!--", end + 3)
        self.setCurrentBlockState(0)


def preview_link_action(url: str, origin: str = "") -> str:
    """预览里点了链接该去哪儿：`"browser"`（系统浏览器）/ `"in_page"`（页内锚点）/ `"ignore"`。

    预览是 `QWebEngineView.setHtml()` 渲染的（`<base href="{origin}">` 指向站点根）：点条目
    链接默认会在预览窗口里跳走、把预览内容换掉（用户 2026-12-15：「点击预览中的蓝链时请默认
    在浏览器里打开」）。所以外链一律交系统浏览器；只有同页 `#锚点`（目录 / 折叠跳转）留在
    预览里滚动。`javascript:` / `data:` 之类不认的链接不理。
    """
    value = str(url or "").strip()
    if not value:
        return "ignore"
    if value.startswith("#"):
        return "in_page"
    try:
        parsed = urlsplit(value)
    except ValueError:
        return "ignore"
    if parsed.scheme not in ("http", "https"):
        return "ignore"
    base = urlsplit(str(origin or "").strip())
    if (base.scheme in ("http", "https") and base.netloc
            and parsed.netloc == base.netloc
            and parsed.path in ("", "/", base.path or "/")):
        return "in_page"                      # 同页锚点（`https://voca.wiki/#…`）
    return "browser"


def build_preview_html(result: Dict[str, Any], origin: str) -> str:
    """照 html 版的 buildDoc()：headhtml 是完整骨架，缺了才自己拼一份。"""
    html = result.get("html") or ""
    head = _strip_scripts(result.get("head") or "", origin)
    css = result.get("css") or ""
    content = ('<div id="content" class="mw-body" role="main">'
               '<div id="mw-content-text" class="mw-body-content">' + html + "</div></div>")
    base = f'<base href="{_escape(origin or "")}">'
    if "<html" in head.lower() and "<body" in head.lower():
        if "<base" not in head.lower():
            head = _insert_after_head_open(head, base)
        document = head
    else:
        document = ('<!DOCTYPE html><html><head><meta charset="utf-8">' + base +
                    "</head><body class=\"mediawiki ltr sitedir-ltr ns-0 ns-subject action-view\">"
                    + "</body></html>")
        document = _insert_style(document, FALLBACK_CSS)
    if css:
        document = _insert_style(document, css, "data-vocawiki-site-css")
    body_close = re.search(r"</body\s*>", document, flags=re.IGNORECASE)
    if body_close:
        document = document[:body_close.start()] + content + document[body_close.start():]
    else:
        document += content
    if not document.lstrip().lower().startswith("<!doctype"):
        document = "<!DOCTYPE html>" + document
    # 站上靠 JS 才挂在页面里的内容（bilibili 播放器）在预览里也补上；没有 H.264 的环境
    # （桌面预览）用 `bilibili` 里的封面 / 标题画一张「封面 + 播放按钮」的卡片
    return preview_shim.mount_embedded_players(document, result.get("bilibili"))


FALLBACK_CSS = """
html, body { margin: 0; padding: 0; background: #fff; }
body { font-family: -apple-system, "Segoe UI", "Microsoft YaHei", sans-serif;
       font-size: 14px; line-height: 1.75; color: #202122; padding: 14px 18px; }
img { max-width: 100%; height: auto; }
a { color: #3366cc; text-decoration: none; }
table { max-width: 100%; }
pre { overflow: auto; }
"""


def error_doc(message: str) -> str:
    return ('<!DOCTYPE html><html><head><meta charset="utf-8"><style>'
            'body{font-family:"Microsoft YaHei",sans-serif;font-size:13px;color:#b32424;'
            'padding:18px;line-height:1.7;word-break:break-word;}</style></head><body>'
            "<b>预览失败</b><br>" + _escape(message) + "</body></html>")


def _escape(text: Any) -> str:
    return (str(text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _strip_scripts(text: str, origin: str = "") -> str:
    """只保留 Vocawiki 同源的外部脚本，供播放器与折叠导航框初始化。

    Wikitext 不能注入 headhtml；外部脚本限制为站点自身，只放行 MediaWiki 配置引导内联脚本。
    """
    trusted = urlsplit(origin or "")
    if trusted.scheme not in ("http", "https") or not trusted.netloc:
        return _SCRIPT_RE.sub("", text or "")

    def keep_trusted_script(match: re.Match) -> str:
        attributes = {}
        for attribute in _ATTRIBUTE_RE.finditer(match.group(1)):
            name = attribute.group(1).lower()
            value = next((item for item in attribute.groups()[1:] if item is not None), "")
            attributes[name] = html_unescape(value)
        source = attributes.get("src")
        if not source:
            if re.search(r"\bmw\.config\.set\s*\(", match.group(2)):
                return match.group(0)
            return ""
        resolved = urlsplit(urljoin(origin, source))
        if (resolved.scheme != trusted.scheme or
                resolved.netloc.lower() != trusted.netloc.lower()):
            return ""

        safe_attributes = [f'src="{html_escape(resolved.geturl(), quote=True)}"']
        for name in sorted(_SAFE_SCRIPT_ATTRIBUTES):
            if name not in attributes:
                continue
            value = attributes[name]
            safe_attributes.append(name if name in ("async", "defer", "nomodule") and not value
                                   else f'{name}="{html_escape(value, quote=True)}"')
        return "<script " + " ".join(safe_attributes) + "></script>"

    return _SCRIPT_RE.sub(keep_trusted_script, text or "")


def _insert_after_head_open(html: str, snippet: str) -> str:
    import re
    return re.sub(r"(<head[^>]*>)", lambda m: m.group(1) + snippet, html, count=1, flags=re.I)


def _insert_style(html: str, css: str, attribute: str = "") -> str:
    # 反斜杠不能写在 f-string 的 {} 里：那只有 Python 3.12+ 才允许，
    # 而 Android 端（p4a v2024.01.21）跑的是 3.11。
    safe_css = str(css).replace("</style", "<\\/style")
    style = f"<style {attribute}>{safe_css}</style>"
    if "</head>" in html:
        return html.replace("</head>", style + "</head>", 1)
    return html + style


def backlink_page_text(item: Dict[str, Any]) -> str:
    """链入替换的一页结果 → 一行提示（✓ 标题（N 处 写法） / ✗ 标题：原因）。

    用户 2026-09-29 要求「成功提醒一个条目一个条目的冒」，所以每页各写一行。
    """
    title = str((item or {}).get("title") or "")
    if (item or {}).get("ok"):
        detail = f"{item.get('count')}处"
        if item.get("kind"):
            detail += f"，{item['kind']}"
        return f"✓ {title}（{detail}）"
    return f"✗ {title}：{item.get('error') or '未改动'}"


class _PageProgress(QtCore.QObject):
    """逐页进度的转发器：工作线程里 `page.emit(item)`，主线程收到就交给 handler。

    链入替换是在 QThread 里跑的（`_run_background`），直接在那边碰控件不安全。
    ⚠️ 必须连到 **QObject 的方法**上（这里 `_deliver`）而不是普通函数 / lambda：
    Qt 只在「接收者是 QObject」时才按线程关系选队列连接，连到普通可调用对象时 PyQt
    按直接调用处理 —— 那就变成在工作线程里写控件了。
    """

    page = QtCore.pyqtSignal(object)

    def __init__(self, handler=None, parent=None):
        super().__init__(parent)
        self._handler = handler
        self.page.connect(self._deliver)

    @QtCore.pyqtSlot(object)
    def _deliver(self, item: Any) -> None:
        if self._handler is not None:
            self._handler(item)


def flush_current_page(api: Any, editor: Any, current_page: Any = None) -> bool:
    """把编辑器里的正文写回 `api`（`submit_all()` 之前必须做一次）。"""
    if api is None or editor is None or current_page is None:
        return False
    setter = getattr(api, "set_text", None)
    if not callable(setter):
        return False
    text = editor.toPlainText()
    setter(text)
    return True


class SubmitPanel(QtWidgets.QWidget):
    """提交页（主窗口里的一页）。流程走到最后一步时点亮，不需要再交回结果。"""

    # 要给用户看的通知（文本, 类型 ok/err/warn/info）—— 主窗口收到就在右下角弹一条
    # （用户 2026-09-29：「提交页的通知也应该一条一条的在左下角通过弹窗的形式弹出来」，
    #   当天又把位置改成了右下角）
    notified = QtCore.pyqtSignal(str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.api = None
        self._busy = False
        self._finished = False
        self._page_name = ""                   # 当前要提交的条目名（可在界面上改）
        self._original_name = ""               # 生成流程算出来的原名（「恢复原名」用）
        self._submit_all_run = False           # 这次提交是不是「全部提交」发起的（见 `_on_submitted`）
        self._result_url = ""                  # 提交成功后拿到的条目地址（给「打开条目」按钮）
        self._workers: List[FunctionWorker] = []
        self._preview_result: Dict[str, Any] = {}
        # 状态行的「世代」：提交 / 保存这些用户主动动作会把世代 +1。
        # 预览是早晚都会回来的后台请求，回来时如果世代变了（期间已经提交过）
        # 就不要再把状态行改写成「预览已更新」——那会把真正的结果盖掉。
        self._status_token = 0
        self._timer = QtCore.QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(700)
        self._timer.timeout.connect(lambda: self._request_preview(silent=False))
        self._build_ui()

    # ------------------------------------------------------------ 界面

    def _build_ui(self) -> None:
        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(0, 10, 0, 10)
        root.setSpacing(6)

        top = QtWidgets.QHBoxLayout()
        name_label = QtWidgets.QLabel("译名", self)
        top.addWidget(name_label)
        self.name_edit = QtWidgets.QLineEdit(self)
        self.name_edit.setMinimumWidth(180)
        self.name_edit.setToolTip("要提交的条目标题（译名部分）；改完会同步改wikitext里的"
                                  "封面文件名、|歌曲名称 的译名与简介里的「（译名）」")
        self.name_edit.editingFinished.connect(self._on_name_edited)
        top.addWidget(self.name_edit)
        suffix_label = QtWidgets.QLabel("后缀", self)
        top.addWidget(suffix_label)
        self.suffix_edit = QtWidgets.QLineEdit(self)
        self.suffix_edit.setPlaceholderText("可留空")
        self.suffix_edit.setMaximumWidth(160)
        self.suffix_edit.setToolTip("消歧义括号里的那一截（`林鵙鹟(TakoyakiKZY)` 的 `TakoyakiKZY`）；"
                                    "留空就不带括号")
        self.suffix_edit.editingFinished.connect(self._on_name_edited)
        top.addWidget(self.suffix_edit)
        self.restore_name_button = QtWidgets.QPushButton("恢复原名", self)
        self.restore_name_button.setVisible(False)
        self.restore_name_button.clicked.connect(self._restore_page_name)
        top.addWidget(self.restore_name_button)
        self.title_label = QtWidgets.QLabel("条目：—", self)
        font = self.title_label.font()
        font.setBold(True)
        self.title_label.setFont(font)
        top.addWidget(self.title_label, 1)
        self.family_check = QtWidgets.QCheckBox("同步大家族模板", self)
        self.family_check.setChecked(True)
        self.family_check.setToolTip("提交条目后把这首歌写进「== 注释 ==」的模板："
                                     "歌手模板按荣誉或「部分非殿堂曲」；P主模板写进投稿年份那一格")
        self.family_check.toggled.connect(lambda _checked: self._describe_family())
        top.addWidget(self.family_check)
        self.auto_preview_check = QtWidgets.QCheckBox("实时预览", self)
        self.auto_preview_check.setChecked(True)
        top.addWidget(self.auto_preview_check)
        self.preview_button = QtWidgets.QPushButton("刷新预览", self)
        self.preview_button.clicked.connect(lambda: self._request_preview(silent=False))
        top.addWidget(self.preview_button)
        self.save_button = QtWidgets.QPushButton("保存到本地", self)
        self.save_button.clicked.connect(self._save_local)
        top.addWidget(self.save_button)
        # 「替换模板」（用户 2026-10-01）：不等提交，直接把模板调用写进条目 —— 弹的还是
        # 提交完弹的那个窗（`_show_backlink_dialog`），只是名单现算。
        self.replace_button = QtWidgets.QPushButton("替换模板", self)
        self.replace_button.setToolTip(
            "直接把模板写进条目（歌姬条目 + 模板里列到的曲子、P主模板则是它的曲目），"
            "弹窗里勾选要改的页面；不用先提交模板页。")
        self.replace_button.clicked.connect(self._replace_template)
        self.replace_button.setVisible(False)
        top.addWidget(self.replace_button)
        self.submit_button = QtWidgets.QPushButton("提交到Vocawiki", self)
        self.submit_button.setDefault(True)
        theme.mark_accent(self.submit_button)      # 默认按钮 = 主按钮（QSS 会加粗，字体也得跟着粗）
        self.submit_button.clicked.connect(self._submit)
        top.addWidget(self.submit_button)
        root.addLayout(top)

        # 多页面（歌姬模板：主模板 + 各年份子页 + 文档）：一页一页切换着看
        # （用户 2026-09-30 要求），也可以「全部提交」。单页面的旧路径不受影响。
        self.pages_row = QtWidgets.QWidget(self)
        pages_layout = QtWidgets.QHBoxLayout(self.pages_row)
        pages_layout.setContentsMargins(0, 0, 0, 0)
        pages_layout.setSpacing(6)
        pages_layout.addWidget(QtWidgets.QLabel("页面", self.pages_row))
        self.pages_combo = QtWidgets.QComboBox(self.pages_row)
        self.pages_combo.setMinimumWidth(320)
        self.pages_combo.setSizeAdjustPolicy(QtWidgets.QComboBox.AdjustToContents)
        self.pages_combo.setToolTip("要生成/提交的页面（顺序就是提交顺序：年份子页 → 文档 → 主模板）；"
                                    "「提交到Vocawiki」只提交当前这一页")
        self.pages_combo.currentIndexChanged.connect(self._on_page_selected)
        pages_layout.addWidget(self.pages_combo)
        self.pages_hint = QtWidgets.QLabel("", self.pages_row)
        self.pages_hint.setStyleSheet("QLabel { color: #54595d; }")
        pages_layout.addWidget(self.pages_hint, 1)
        # 跳过（用户 2026-09-30 要求）：年份子页之前已经传过 / 在站上手改过时，
        # 一页页点「跳过」，或者一键把维基上已经有的页面全标上
        self.skip_button = QtWidgets.QPushButton("跳过", self.pages_row)
        self.skip_button.setToolTip(
            "这一页不提交，直接看下一页（「全部提交」不会碰标了跳过的页）；"
            "当前页已经标过时，这里会变成「取消跳过」")
        self.skip_button.clicked.connect(self._skip_current)
        pages_layout.addWidget(self.skip_button)
        self.skip_existing_button = QtWidgets.QPushButton("跳过已存在的", self.pages_row)
        self.skip_existing_button.setToolTip(
            "一次把**维基上已经有**的页面全标成「跳过」（年份子页之前传过、或在站上改过，"
            "不想被覆盖时用）；标完可以逐页再取消（那一页点「取消跳过」）")
        self.skip_existing_button.clicked.connect(self._skip_existing)
        pages_layout.addWidget(self.skip_existing_button)
        self.submit_all_button = QtWidgets.QPushButton("全部提交", self.pages_row)
        self.submit_all_button.setToolTip("把还没提交过（或提交后又改过）的页面接着顺序全部提交")
        self.submit_all_button.clicked.connect(self._submit_all)
        pages_layout.addWidget(self.submit_all_button)
        self.pages_row.setVisible(False)
        root.addWidget(self.pages_row)

        summary_row = QtWidgets.QHBoxLayout()
        summary_row.addWidget(QtWidgets.QLabel("提交摘要", self))
        self.summary_edit = QtWidgets.QLineEdit(self)
        summary_row.addWidget(self.summary_edit, 1)
        self.redirect_label = QtWidgets.QLabel("", self)
        self.cover_label = QtWidgets.QLabel("", self)
        summary_row.addWidget(self.redirect_label)
        summary_row.addWidget(self.cover_label)
        root.addLayout(summary_row)

        self.family_label = QtWidgets.QLabel("", self)
        self.family_label.setWordWrap(True)
        self.family_label.setStyleSheet("QLabel { color: #54595d; }")
        root.addWidget(self.family_label)
        self.disambig_label = QtWidgets.QLabel("", self)
        self.disambig_label.setWordWrap(True)
        self.disambig_label.setStyleSheet("QLabel { color: #54595d; }")
        root.addWidget(self.disambig_label)

        # 「被移动条目改名」（用户 2026-11-11）：同名条目的裸标题让出来时，那条旧条目要改叫什么
        # 是工具算的，但未必合适（`Liar(Sasanomaly)` → `Liar(猫菠萝)`）——只有 MODE_MOVE 才有
        # 这件事可改，其它处理方式（只改自己名字 / 往已有消歧义页补一行）不给输入口。
        self.move_row = QtWidgets.QWidget(self)
        move_layout = QtWidgets.QHBoxLayout(self.move_row)
        move_layout.setContentsMargins(0, 0, 0, 0)
        move_layout.setSpacing(6)
        move_layout.addWidget(QtWidgets.QLabel("被移动条目改名", self.move_row))
        self.move_edit = QtWidgets.QLineEdit(self.move_row)
        self.move_edit.setMinimumWidth(220)
        self.move_edit.setMaximumWidth(320)
        self.move_edit.setToolTip("让出裸标题的那条同名条目会改成这个名字（默认按它的P主算）；"
                                  "改这里会同步更新顶部的同名条目模板")
        self.move_edit.editingFinished.connect(self._on_move_edited)
        move_layout.addWidget(self.move_edit)
        self.move_hint = QtWidgets.QLabel("", self.move_row)
        self.move_hint.setStyleSheet("QLabel { color: #54595d; }")
        move_layout.addWidget(self.move_hint, 1)
        self.move_row.setVisible(False)
        root.addWidget(self.move_row)

        splitter = QtWidgets.QSplitter(QtCore.Qt.Horizontal, self)
        editor_holder = QtWidgets.QWidget(splitter)
        editor_layout = QtWidgets.QVBoxLayout(editor_holder)
        editor_layout.setContentsMargins(0, 0, 0, 0)
        editor_head = QtWidgets.QLabel(
            "Wikitext（可直接编辑 · Ctrl+S保存到本地 · Ctrl+Enter提交）", editor_holder)
        editor_layout.addWidget(editor_head)
        self.editor = QtWidgets.QPlainTextEdit(editor_holder)
        self.editor.setLineWrapMode(QtWidgets.QPlainTextEdit.NoWrap)
        self.editor.setStyleSheet("QPlainTextEdit { background: #ffffff; }")
        theme.scale_font(self.editor, theme.MONO_SIZE_PX, mono=True)
        self._wikitext_highlighter = WikitextHighlighter(self.editor.document())
        self.editor.textChanged.connect(self._schedule_preview)
        editor_layout.addWidget(self.editor, 1)
        splitter.addWidget(editor_holder)

        preview_holder = QtWidgets.QWidget(splitter)
        preview_layout = QtWidgets.QVBoxLayout(preview_holder)
        preview_layout.setContentsMargins(0, 0, 0, 0)
        head_row = QtWidgets.QHBoxLayout()
        head_row.addWidget(QtWidgets.QLabel("预览", preview_holder))
        self.preview_hint = QtWidgets.QLabel("尚未预览", preview_holder)
        self.preview_hint.setStyleSheet("QLabel { color: #72777d; }")
        head_row.addStretch(1)
        head_row.addWidget(self.preview_hint)
        preview_layout.addLayout(head_row)
        self.preview_view = _create_preview_view(preview_holder)
        if self.preview_view is not None:
            preview_layout.addWidget(self.preview_view, 1)
        else:
            # 没有 QtWebEngine 时给个占位，免得这里空一块（下面的按钮直接在浏览器里打开）
            self.preview_placeholder = QtWidgets.QLabel(
                "当前环境没有QtWebEngine，预览改在系统浏览器里打开。", preview_holder)
            self.preview_placeholder.setAlignment(QtCore.Qt.AlignCenter)
            self.preview_placeholder.setStyleSheet("QLabel { color: #72777d; }")
            preview_layout.addWidget(self.preview_placeholder, 1)
        self.browser_button = QtWidgets.QPushButton("在浏览器里打开预览", preview_holder)
        self.browser_button.clicked.connect(self._open_preview_in_browser)
        self.browser_button.setVisible(self.preview_view is None)
        preview_layout.addWidget(self.browser_button)
        splitter.addWidget(preview_holder)
        splitter.setSizes([640, 640])
        root.addWidget(splitter, 1)

        footer = QtWidgets.QHBoxLayout()
        self.status_label = QtWidgets.QLabel("就绪", self)
        footer.addWidget(self.status_label)
        self.login_label = QtWidgets.QLabel("", self)
        self.login_label.setStyleSheet("QLabel { color: #ac6600; font-weight: 600; }")
        footer.addWidget(self.login_label)
        footer.addStretch(1)
        # 提交成功后用它打开条目（以前是那个居中弹窗里的按钮，用户 2026-09-29 要求
        # 不要再弹居中窗口，所以把「打开条目」挪到底部这一行）
        self.open_button = QtWidgets.QPushButton("在浏览器中打开条目", self)
        self.open_button.setVisible(False)
        self.open_button.clicked.connect(self._open_entry_in_browser)
        footer.addWidget(self.open_button)
        root.addLayout(footer)

        shortcut_save = QtWidgets.QShortcut(QtGui.QKeySequence("Ctrl+S"), self)
        shortcut_save.activated.connect(self._save_local)
        shortcut_submit = QtWidgets.QShortcut(QtGui.QKeySequence("Ctrl+Return"), self)
        shortcut_submit.activated.connect(self._submit)

    # ------------------------------------------------------------ 启动

    def start(self, payload: Dict[str, Any]) -> None:
        api = (payload or {}).get("api")
        self.api = api
        self._finished = False
        self._result_url = ""
        self.open_button.setVisible(False)
        if api is None:
            return
        context = api.get_context()
        self._context = context
        # 只有模板流程（P主 / 歌姬）才有「回写名单」，也就才有「替换模板」这一步
        self.replace_button.setVisible(callable(getattr(api, "plan_entries", None)))
        self._load_pages(context)
        self._show_context(context)
        self.editor.setFocus()

    def _show_context(self, context: Dict[str, Any]) -> None:
        """按当前页的上下文铺界面（切页面时也走这里）。"""
        self.summary_edit.setText(context.get("summary") or "")
        self._apply_page_name(str(context.get("page") or ""))
        self.editor.blockSignals(True)
        self.editor.setPlainText(getattr(self.api, "_wikitext", "") or "")
        self.editor.blockSignals(False)
        can_submit = bool(context.get("canSubmit"))
        self.login_label.setText("" if can_submit else "未登录Vocawiki，只能预览与编辑，无法提交")
        self._describe_redirect(context)
        self._describe_cover(context)
        self._describe_disambig(context)
        self._describe_family()
        self._apply_kind(context)
        self._update_skip_button()
        self._set_actions_enabled()
        self._request_preview(silent=False)

    # ------------------------------------------------------------ 条目名（可改）
    def _apply_page_name(self, name: str) -> None:
        """把条目名铺到两个输入框上（`译名` + `消歧义后缀`），并记下「原名」。"""
        base, suffix = page_rename.split_title(name)
        self._page_name = name
        if not self._original_name:
            self._original_name = name
        for edit, value in ((self.name_edit, base), (self.suffix_edit, suffix)):
            edit.blockSignals(True)
            edit.setText(value)
            edit.blockSignals(False)
        self._refresh_title_label()
        self.restore_name_button.setVisible(name != self._original_name)

    def _typed_page_name(self) -> str:
        return page_rename.join_title(self.name_edit.text(), self.suffix_edit.text())

    def _refresh_title_label(self) -> None:
        name = self._typed_page_name() or "—"
        self.title_label.setText(f"条目：{name}")

    def _on_name_edited(self) -> None:
        """改了译名 / 后缀：让提交接口把 wikitext、消歧义、封面名一起改掉。"""
        self._refresh_title_label()
        if self.api is None:
            return
        name = self._typed_page_name()
        if not name or name == self._page_name:
            self.restore_name_button.setVisible(
                bool(self._original_name) and self._typed_page_name() != self._original_name)
            return
        result = self.api.rename(name, self.editor.toPlainText())
        context = (result or {}).get("context") or {}
        self._page_name = str(context.get("page") or name)
        before = self.editor.toPlainText()
        after = getattr(self.api, "_wikitext", "") or ""
        if after != before:
            self.editor.blockSignals(True)
            self.editor.setPlainText(after)
            self.editor.blockSignals(False)
            self._request_preview(silent=False)
        self._describe_redirect(context)
        self._describe_cover(context)
        self._describe_disambig(context)
        self.restore_name_button.setVisible(self._page_name != self._original_name)
        changes = (result or {}).get("changes") or []
        self.set_status(
            f"条目名已改成「{self._page_name}」" +
            (f"（同步改了{'、'.join(changes)}）" if changes else "（wikitext里没有需要改的地方）"),
            "ok")

    def _restore_page_name(self) -> None:
        """「恢复原名」：回到生成流程算出来的那个名字。"""
        if not self._original_name or self.api is None:
            return
        base, suffix = page_rename.split_title(self._original_name)
        for edit, value in ((self.name_edit, base), (self.suffix_edit, suffix)):
            edit.blockSignals(True)
            edit.setText(value)
            edit.blockSignals(False)
        self._on_name_edited()

    # ------------------------------------------------------------ 多页面
    def _load_pages(self, context: Dict[str, Any]) -> None:
        """摆出页面选择器（只有一页时整行收起来），并去核一遍「维基上已经有哪些页」。"""
        self._pages = [dict(page) for page in (context.get("pages") or [])]
        current = int(context.get("pageIndex") or 0)
        self._refresh_page_labels(current)
        self._check_existing()

    def _page_list(self) -> List[dict]:
        """当前页面清单（API 有 `pages()` 就用它 —— 那里带着「维基上已有 / 已跳过」状态）。"""
        getter = getattr(self.api, "pages", None)
        if callable(getter):
            fresh = getter()
            if isinstance(fresh, (list, tuple)):
                self._pages = [dict(page) for page in fresh]
        return list(getattr(self, "_pages", []) or [])

    @property
    def _multi_page(self) -> bool:
        """是不是多页面流程（歌姬模板：分类页 + 各年份子页 + 文档 + 主模板）。"""
        return len(self._page_list()) > 1

    def _current_page_data(self) -> Dict[str, Any]:
        pages = self._page_list()
        index = self.pages_combo.currentIndex()
        return pages[index] if 0 <= index < len(pages) else {}

    def _page_label(self, index: int, page: Dict[str, Any]) -> str:
        """列表里一页的写法：`2. Template:歌爱雪/2010（2010年（12 首）· 维基上已有 · 已跳过）`。"""
        marks: List[str] = []
        if page.get("exists"):
            marks.append("维基上已有")
        if page.get("skipped"):
            marks.append("已跳过")
        detail = " · ".join([part for part in (str(page.get("note") or ""), *marks) if part])
        label = f"{index + 1}. {page.get('name') or ''}"
        return f"{label}（{detail}）" if detail else label

    def _refresh_page_labels(self, index: Optional[int] = None) -> None:
        """按最新的「维基上已有 / 已跳过」重画列表（默认保持当前选中的那一页）。"""
        pages = self._page_list()
        if index is None:
            index = self.pages_combo.currentIndex()
        self.pages_combo.blockSignals(True)
        try:
            self.pages_combo.clear()
            for position, page in enumerate(pages):
                self.pages_combo.addItem(self._page_label(position, page))
            count = self.pages_combo.count()
            self.pages_combo.setCurrentIndex(max(0, min(int(index), count - 1)))
        finally:
            self.pages_combo.blockSignals(False)
        self._current_page = self.pages_combo.currentIndex()
        self.pages_row.setVisible(len(pages) > 1)
        self._update_page_hint()
        self._update_skip_button()
        self._set_actions_enabled()

    def _update_page_hint(self) -> None:
        """选择器旁边那句提示：页数 + 维基上已有 / 已跳过 / 还差几张没交。"""
        pages = self._page_list()
        if len(pages) <= 1:
            return
        existing = sum(1 for page in pages if page.get("exists"))
        skipped = sum(1 for page in pages if page.get("skipped"))
        extra = ""
        if existing:
            extra += f"；维基上已有{existing}页（不想覆盖就点「跳过已存在的」）"
        if skipped:
            extra += f"；已跳过{skipped}页"
        pending = self._pending_pages()
        if pending:
            extra += f"；还差{pending}页没交"
        self.pages_hint.setText(
            f"共{len(pages)}个页面；「提交到Vocawiki」只提交当前这一页"
            f"（Ctrl+Enter也是），要一次提交完点「全部提交」{extra}")

    def _update_skip_button(self) -> None:
        """当前页已经标过跳过时，按钮变成「取消跳过」。"""
        if hasattr(self, "skip_button"):
            self.skip_button.setText("取消跳过" if self._current_page_data().get("skipped")
                                     else "跳过")

    def _set_actions_enabled(self) -> None:
        """摆好「提交 / 全部提交 / 跳过 / 取消跳过 / 跳过已存在的」能不能点。

        用户 2026-10-01：这几个按钮以前只有**提交过一次之后**才会解禁
        （`_enable_actions()` 只在 `_on_submitted()` 里调），面板刚铺好时它们是灰的，
        得先点一次「提交到 Vocawiki」才能去跳页 —— 现在改成**面板一就绪就能点**。

        判断只看三件事：有话可做（API 在、没在忙、这轮没结束）+ 至少有一页；
        「提交」类还要登录着（`canSubmit`），临跳页不需要登录。
        """
        ready = self.api is not None and not self._busy and not self._finished
        pages = bool(self._page_list())
        can_submit = ready and bool((self._context or {}).get("canSubmit"))
        self.submit_button.setEnabled(can_submit)
        self.submit_all_button.setEnabled(can_submit and pages)
        self.skip_button.setEnabled(ready and pages)
        self.skip_existing_button.setEnabled(ready and pages)

    def _check_existing(self) -> None:
        """后台核一遍「维基上已经有哪些页」（分类页要不要建也看它）。"""
        checker = getattr(self.api, "check_existing", None)
        if callable(checker):
            self._run_background(checker, self._on_existing)

    def _on_existing(self, result: Any) -> None:
        if isinstance(result, dict):
            self._refresh_page_labels()

    def _skip_current(self) -> None:
        """把当前页标成「跳过」并切到下一页；已标过的就取消（用户 2026-09-30）。"""
        skipper = getattr(self.api, "skip", None)
        if not callable(skipper) or self._busy:
            return
        index = self.pages_combo.currentIndex()
        page = self._current_page_data()
        name = str(page.get("name") or "")
        want = not bool(page.get("skipped"))
        result = skipper(index, want)
        result = result if isinstance(result, dict) else {}
        self._refresh_page_labels(index)
        if not result.get("ok", True):
            self.set_status(str(result.get("error") or "跳过失败"), "err")
            return
        self.set_status(f"{'已跳过' if want else '已取消跳过'}「{name}」", "warn" if want else "")
        if want:
            self._goto_next_open(index)

    def _skip_existing(self) -> None:
        """一键把维基上已经有的页面全标成跳过（之后可以逐页再取消）。"""
        skipper = getattr(self.api, "skip_existing", None)
        if not callable(skipper) or self._busy:
            return
        self.set_status("正在核对维基上已经有哪些页面…")
        self._run_background(skipper, self._on_skip_existing)

    def _on_skip_existing(self, result: Any) -> None:
        if not isinstance(result, dict):
            return
        names = [str(name) for name in (result.get("skipped") or [])]
        self._refresh_page_labels()
        if not names:
            self.set_status("维基上还没有这些页面（或都已经标过跳过了）", "warn")
            return
        self.set_status(f"已跳过{len(names)}个维基上已有的页面：" + "、".join(names), "warn")
        if self._current_page_data().get("skipped"):
            self._goto_next_open(self.pages_combo.currentIndex())

    def _goto_next_open(self, index: int) -> None:
        """跳到下一个没标跳过的页（都标了就说一声，别再转圈）。"""
        pages = self._page_list()
        for offset in range(1, len(pages) + 1):
            candidate = (index + offset) % len(pages)
            if not pages[candidate].get("skipped"):
                self.pages_combo.setCurrentIndex(candidate)
                return
        self.set_status("所有页面都标了「跳过」，没有可提交的了", "warn")

    def _on_page_selected(self, index: int) -> None:
        """换页面：先把当前页改过的正文存回去，再切到那一页重新铺界面。"""
        if self.api is None or not hasattr(self.api, "select"):
            return
        if getattr(self, "_current_page", None) is not None and \
                self._current_page != index:
            setter = getattr(self.api, "set_text", None)
            if callable(setter):
                setter(self.editor.toPlainText())
        text = self.api.select(int(index))
        if text is None:
            return
        self._current_page = int(index)
        self._status_token += 1                     # 旧页面的预览结果别再改状态行
        self.preview_hint.setText("尚未预览")
        self._show_context(self.api.get_context())

    def _apply_kind(self, context: Dict[str, Any]) -> None:
        """按提交的东西调界面：模板页（P主 / 歌姬模板）不需要条目那一套信息。

        重定向 / 封面 / 同名条目 / 大家族模板都是**条目**才有的东西，
        模板页上留着那四行只是干扰（`get_context()` 会带 `kind`）。
        """
        is_template = context.get("kind") == "template"
        for label in (self.redirect_label, self.cover_label, self.disambig_label,
                      self.family_label):
            label.setVisible(not is_template)
        if is_template:
            self.move_row.setVisible(False)
            self.family_check.setVisible(False)
            index = int(context.get("pageIndex") or 0)
            extra = f"（第{index + 1}/{len(self._pages)}页）" if len(getattr(self, "_pages", [])) > 1 else ""
            self.title_label.setText(f"模板页：{context.get('page') or '—'}{extra}"
                                     f" · 文件：{context.get('file') or '—'}")
            return
        self.title_label.setText(f"条目：{context.get('page') or '—'} · 文件：{context.get('file') or '—'}")

    def reset(self) -> None:
        """丢掉上一轮的内容（「清除对话记录 → 重新开始」时由主窗口调）。

        新一轮还没跑到这一步，页面上不该再摆着上一首歌的条目 / 预览（用户 2026-09 反馈）。
        """
        self.api = None
        self._context = {}
        self._finished = True                 # 旧页面上的按钮不该还能提交
        self._status_token += 1               # 让迟到的预览结果失效，别把状态行改回去
        self._timer.stop()
        self.title_label.setText("条目：—")
        self.summary_edit.clear()
        self.editor.blockSignals(True)
        self.editor.clear()
        self.editor.blockSignals(False)
        for label in (self.redirect_label, self.cover_label, self.disambig_label,
                      self.family_label, self.login_label):
            label.clear()
        self._apply_move_row({})             # 「被移动条目改名」那一格也收起来
        self._set_actions_enabled()          # api / _pages 都清空了 → 四个按钮一并置灰
        self.preview_hint.setText("尚未预览")
        self._preview_result = {}
        self._preview_cover = None
        self._preview_covers = []
        self._result_url = ""
        self._pages = []
        self._current_page = None
        self.pages_combo.blockSignals(True)
        self.pages_combo.clear()
        self.pages_combo.blockSignals(False)
        self.pages_row.setVisible(False)
        if hasattr(self, "skip_button"):
            self.skip_button.setText("跳过")
        if hasattr(self, "open_button"):
            self.open_button.setVisible(False)
        self._show_preview_html("")
        self.set_status("等新一轮生成…")
        self._hide_own_tab()

    def _hide_own_tab(self) -> None:
        """「提交」页重新变灰：清完对话记录后，这一页要等新一轮生成再点亮。

        以前只清内容、不禁用标签，用户 2026-10-20 反馈「提交页的内容清了但标签还是亮的」。
        """
        window = self.window()
        page_index = getattr(window, "page_index", None)
        tabs = getattr(window, "tabs", None)
        if not callable(page_index) or tabs is None:
            return
        index = page_index("submit")
        if index < 0:
            return
        prompt_tab = getattr(window, "prompt_tab", None)
        if prompt_tab is not None and tabs.currentIndex() == index:
            tabs.setCurrentWidget(prompt_tab)     # 先离开这一页，再禁用（当前页不该是灰的）
        tabs.setTabEnabled(index, False)

    def set_status(self, text: str, kind: str = "") -> None:
        color = {"ok": "#14866d", "err": "#b32424", "warn": "#ac6600"}.get(kind, "#54595d")
        self.status_label.setStyleSheet(f"QLabel {{ color: {color}; }}")
        # 长报错（提交失败：接口返回 500 …）只显示前半句，全文挂 tooltip
        widgets.set_status_text(self.status_label, text, compact=(kind == "err"))
        self.notify(text, kind)

    def notify(self, text: str, kind: str = "") -> None:
        """把要提醒用户的事发出去（左下角的通知卡片用）。

        只有「有结果」的消息（ok / err / warn）才弹：进度提示（「提交中…」「预览已更新」…）
        不弹，不然一直在左下角闪。多步消息（提交成功那一长串，步骤间用「；」接）拆成一条一条。
        """
        if kind not in ("ok", "err", "warn"):
            return
        for part in str(text or "").split("；"):
            part = part.strip()
            if part:
                self.notified.emit(part, kind)

    def _describe_redirect(self, context: Dict[str, Any]) -> None:
        if context.get("createRedirect") and context.get("redirect"):
            target = context.get("redirectTarget") or context.get("page")
            self.redirect_label.setText(
                f"将创建重定向：{context.get('redirect')} → {target}")
        elif context.get("createRedirect"):
            self.redirect_label.setText("已开启重定向，但日文原名与条目名相同，将跳过")
        else:
            self.redirect_label.setText("未开启日文原名重定向")

    def _describe_cover(self, context: Dict[str, Any]) -> None:
        cover = context.get("cover")
        versions = context.get("versionCovers") or []
        extra = [item for item in versions if item.get("exists")]
        if cover and cover.get("exists"):
            characters = cover.get("characters") or []
            suffix = f"（歌姬分类：{'、'.join(characters)}）" if characters else ""
            text = f"提交时一并上传封面：{cover.get('wikiName')}{suffix}"
        elif cover:
            text = "未找到本地封面文件，将跳过上传"
        else:
            text = "未下载封面，将跳过上传"
        if extra:
            # 其他版本的封面（样式页里为各版本「导入图片」选的）
            text += "；其他版本封面：" + "、".join(str(item.get("wikiName")) for item in extra)
        elif versions:
            text += "；其他版本没有导入封面，跳过上传"
        self.cover_label.setText(text)

    def _describe_disambig(self, context: Dict[str, Any]) -> None:
        info = context.get("disambig") or {}
        self._apply_move_row(info)
        if not info.get("needed"):
            self.disambig_label.setText(
                "同名条目：" + (str(info.get("note")) if info.get("note") else "没有同名条目，按普通条目上传"))
            return
        self.disambig_label.setText(
            f"同名条目：本条目将上传到「{info.get('title')}」（共{info.get('total') or 1}个同名条目），"
            "正在检查处理方式…")
        self._run_background(self.api.disambig_plan, self._on_disambig_plan)

    def _on_disambig_plan(self, result: Dict[str, Any]) -> None:
        lines = (result or {}).get("lines") or []
        self.disambig_label.setText("同名条目：" + ("；".join(lines) if lines else "无需处理"))

    def _apply_move_row(self, info: Dict[str, Any]) -> None:
        """「被移动条目改名」那一格：只有要移动旧条目时才摆出来，并把计划里的名字填进去。"""
        target = str((info or {}).get("moveTarget") or "")
        self.move_row.setVisible(bool(target))
        if not target:
            self.move_edit.blockSignals(True)
            self.move_edit.clear()
            self.move_edit.blockSignals(False)
            self.move_hint.setText("")
            return
        self.move_edit.blockSignals(True)
        self.move_edit.setText(target)
        self.move_edit.blockSignals(False)
        self.move_hint.setText(f"「{info.get('moveFrom') or ''}」将移动到这个名字")

    def _on_move_edited(self) -> None:
        """改了「被移动条目改名」：让提交接口改计划与顶部模板，再把结果同步回界面。"""
        if self.api is None or not self.move_edit.text().strip():
            return
        text = self.move_edit.text()
        self._run_background(lambda: self.api.set_move_target(text, self.editor.toPlainText()),
                             self._on_move_done)

    def _on_move_done(self, result: Dict[str, Any]) -> None:
        result = result or {}
        info = (result.get("context") or {}).get("disambig") or {}
        if not result.get("ok"):
            self._apply_move_row(info)                  # 回滚到计划里的名字
            self.set_status("被移动条目改名失败：" + str(result.get("error") or ""), "err")
            return
        after = getattr(self.api, "_wikitext", "") or ""
        if after != self.editor.toPlainText():
            self.editor.blockSignals(True)
            self.editor.setPlainText(after)
            self.editor.blockSignals(False)
            self._request_preview(silent=False)
        self._apply_move_row(info)
        self._describe_disambig(result.get("context") or self._context or {})
        changes = result.get("changes") or []
        message = (f"被移动条目已改名为「{info.get('moveTarget')}」"
                   + (f"（同步改了{'、'.join(changes)}）" if changes else ""))
        warning = str(result.get("warning") or "")
        self.set_status(message + (f"；{warning}" if warning else ""), "warn" if warning else "ok")

    def _describe_family(self) -> None:
        family = (self._context or {}).get("family") or {}
        if not family.get("available"):
            self.family_check.setVisible(False)
            self.family_label.setText("大家族模板：注释区没有可同步的模板")
            return
        self.family_check.setVisible(True)
        if not self.family_check.isChecked():
            self.family_label.setText("大家族模板：已关闭同步")
            return
        self.family_label.setText("大家族模板：正在检查…")
        self._run_background(self.api.family_plan, lambda result: self.family_label.setText(
            "大家族模板：" + ("；".join((result or {}).get("lines") or []) or
                          str((result or {}).get("error") or "没有需要改动的地方"))))

    # ------------------------------------------------------------ 预览

    def _schedule_preview(self) -> None:
        if self.auto_preview_check.isChecked() and not self._busy:
            self._timer.start()

    def _request_preview(self, silent: bool = False) -> None:
        if self.api is None:
            return
        text = self.editor.toPlainText()
        token = self._status_token
        self.preview_hint.setText("预览中…")
        # silent 由 _run_background 按位置传进来，多出来的位置参数由 *extra 吃掉
        self._run_background(lambda: self.api.preview(text),
                             lambda result, *extra: self._on_preview(result, silent, token),
                             silent=False)

    def _on_preview(self, result: Dict[str, Any], silent: bool = False,
                    token: Optional[int] = None) -> None:
        fresh = token is None or token == self._status_token
        if not result or result.get("error"):
            message = (result or {}).get("error") or "未知错误"
            self.preview_hint.setText("预览失败")
            self._show_preview_html(error_doc(str(message)))
            if not silent and fresh:
                self.set_status(f"预览失败：{message}", "err")
            return
        origin = (self._context or {}).get("origin") or ""
        self._preview_origin = origin
        document = build_preview_html(result, origin)
        self._show_preview_html(document)
        cover = result.get("cover")
        self._preview_cover = cover
        self._preview_covers = result.get("covers") or ([cover] if cover else [])
        self.preview_hint.setText("已更新 " + QtCore.QTime.currentTime().toString("HH:mm:ss")
                                  + ("（含站点CSS）" if result.get("css") else ""))
        if not silent and fresh:
            self.set_status("预览已更新")

    def _show_preview_html(self, document: str) -> None:
        self._preview_document = document
        view = self.preview_view
        if view is None:
            return
        page = view.page()
        if page is not None and hasattr(page, "set_origin"):
            page.set_origin(getattr(self, "_preview_origin", ""))
        view.setHtml(document)
        covers = getattr(self, "_preview_covers", None)
        if covers:
            # 等页面渲染完再把「尚未上传」的封面换成本地图片（主版本 + 各其他版本）
            QtCore.QTimer.singleShot(
                400, lambda: view.page().runJavaScript(
                    PREVIEW_JS % json.dumps(covers, ensure_ascii=False)))

    def _open_preview_in_browser(self) -> None:
        document = getattr(self, "_preview_document", "")
        if not document:
            self._request_preview(silent=False)
            return
        path = Path(tempfile.gettempdir()) / "vocawiki-preview.html"
        try:
            path.write_text(document, encoding="utf-8")
        except OSError as e:
            self.set_status(f"写入预览文件失败：{e}", "err")
            return
        webbrowser.open(path.as_uri())

    # ------------------------------------------------------------ 保存 / 提交

    def _save_local(self) -> None:
        if self.api is None:
            return
        self._status_token += 1               # 以后回来的预览结果别再改状态行
        result = self.api.save(self.editor.toPlainText())
        if result.get("ok"):
            self.set_status("✓ " + str(result.get("message") or "已保存到本地文件"), "ok")
        else:
            self.set_status("保存失败：" + str(result.get("error") or "未知错误"), "err")

    def _submit(self) -> None:
        if self.api is None or self._busy or self._finished:
            return
        self._status_token += 1               # 以后回来的预览结果别再改状态行
        self._busy = True
        self._submit_all_run = False
        self._set_actions_enabled()           # 提交期间四个按钮都按下去
        self.set_status("提交中…")
        text = self.editor.toPlainText()
        summary = self.summary_edit.text()
        family = bool((self._context or {}).get("family", {}).get("available")
                      and self.family_check.isChecked())
        self._run_background(lambda: self.api.submit(text, summary, family), self._on_submitted)

    def _submit_all(self) -> None:
        """把还没提交过（或提交后又改过）的页面按顺序全部提交（歌姬模板会有好几个页面）。"""
        if self.api is None or self._busy or self._finished:
            return
        submit_all = getattr(self.api, "submit_all", None)
        if not callable(submit_all):
            self._submit()
            return
        self._status_token += 1
        self._busy = True
        self._submit_all_run = True
        self._set_actions_enabled()
        self.set_status("正在按顺序提交所有页面…")
        summary = self.summary_edit.text()
        # ⚠️ 先把当前页编辑器里的正文写回 api，再「全部提交」：否则用户在这一页改的内容
        # 还没进 `api._texts`，`submit_all()` 会把它当成「内容没变」跳过 —— 用户 2026-12-13
        # 报的「点全部提交没反应」（只有切页时 `_on_page_selected()` 才会 set_text）。
        flush_current_page(self.api, self.editor, getattr(self, "_current_page", None))
        progress = _PageProgress(lambda text: self.set_status(text))
        self._run_background(lambda: submit_all(summary, progress.page.emit),
                             self._on_submitted)

    def _on_submitted(self, result: Dict[str, Any]) -> None:
        self._busy = False
        if not result or not result.get("ok"):
            error = (result or {}).get("error") or "未知错误"
            self.set_status(f"提交失败：{error}", "err")
            self._enable_actions()
            self.login_label.setText("窗口保持打开，可修改后按Ctrl+Enter重试提交。")
            self.login_label.setStyleSheet("QLabel { color: #ac6600; font-weight: 600; }")
            return
        message = str(result.get("message") or "已完成")
        self._result_url = str(result.get("url") or "")
        self.open_button.setVisible(bool(self._result_url))
        self._finish_status(message)
        backlinks = result.get("backlinks") or []
        # 回写（「替换模板」）窗什么时候自动弹：
        # * 单页面流程 —— 交完就弹（以前的行为）；
        # * 多页面（歌姬模板：主模板 + 各年份子页 + 文档）—— **只有「全部提交」才弹**。
        #   用户 2026-10-01：「提交到 Vocawiki」在多页面时只交当前这一页，
        #   点一下弹一次回写窗太吵 —— 单页提交不再自动弹，随时可以点「替换模板」按钮手动弹，
        #   或者用「全部提交」把剩下的页面一口气交完再弹。
        if backlinks and (not self._multi_page or self._submit_all_run):
            self._enable_actions()
            self._show_backlink_dialog(result)
        # 歌姬模板是多页面（年份子页十几二十页）：交完一页**不**把窗口收了 ——
        # 用户可能还要跳过几页 / 改完再交（用户 2026-09-30）
        self._finished = not self._multi_page
        self._refresh_page_labels()          # 里面会按最新状态重摆四个按钮

    def _enable_actions(self) -> None:
        """后台动作回来后重新放开按钮（统一走 `_set_actions_enabled()`）。"""
        self._set_actions_enabled()

    def _pending_pages(self) -> Optional[int]:
        """还有几页没提交（`None` = 这个 API 说不清，按「已经全部做完」处理）。"""
        getter = getattr(self.api, "pending", None)
        if not callable(getter):
            return None
        result = getter()
        return len(result) if isinstance(result, (list, tuple)) else None

    def _open_entry_in_browser(self) -> None:
        if self._result_url:
            webbrowser.open(self._result_url)

    def _finish_status(self, message: str) -> None:
        """收尾：右下角一条一条弹结果，底部状态栏只写「已完成所有操作」。

        用户 2026-09-29 要求：提交完**不要**再弹居中对话框，底部那一行也别写一长串 ——
        一句「已完成所有操作」就行，详细步骤放 tooltip 里（右下角的卡片已经一条一条弹了）。
        """
        self.status_label.setStyleSheet("QLabel { color: #14866d; }")
        widgets.set_status_text(self.status_label, "✓ 已完成所有操作")
        self.status_label.setToolTip(message)
        self.notify(message, "ok")

    # ------------------------------------------------------------ 替换模板

    def _replace_template(self) -> None:
        """直接弹「替换模板」窗（用户 2026-10-01）：名单现算，不等提交。

        弹的就是提交完那个窗（`_show_backlink_dialog`）；歌姬模板的名单是「歌姬条目 +
        模板里列到的曲子」，P主模板是它的曲目（`plan_entries()` 两边的形状一样，
        差别只在 P主那边要多传一段当前 wikitext）。
        """
        # 歌姬模板按当前页取名单：在某一年的子页上只列这一年的曲子、只写这一年份的模板
        # （用户 2026-12-15）；主模板 / 文档页 / 分类页、以及 P主模板都还是全量。
        planner = getattr(self.api, "replace_entries", None)
        if not callable(planner):
            planner = getattr(self.api, "plan_entries", None)
        if not callable(planner) or self._busy:
            return
        text = self.editor.toPlainText()
        page = str((self._current_page_data() or {}).get("name") or "")
        self._replace_page = page
        self.set_status("正在核对要把模板写进哪些条目…")
        self._run_background(lambda: self._plan_replace(planner, text, page),
                             self._on_replace_plan)

    @staticmethod
    def _plan_replace(planner, text: str, page: str = "") -> Any:
        """`replace_entries(page)` 收当前页名、`plan_entries(text)` 收当前 wikitext、
        `plan_entries()` 不收参数 —— 三种都叫得上。"""
        if page:
            try:
                return planner(page)
            except TypeError:
                pass
        try:
            return planner(text)
        except TypeError:
            return planner()

    def _on_replace_plan(self, entries: Any) -> None:
        items = [dict(item) for item in (entries or []) if isinstance(item, dict)]
        if not items:
            self.set_status("没有需要替换模板的条目", "warn")
            return
        # 当前页是年份子页时，只替换这一年的模板；标题 / 提示也写明这一点
        page_name = str(getattr(self, "_replace_page", "") or "")
        year = ""
        for page in self._page_list():
            if page_name and page.get("name") == page_name and page.get("kind") == "year":
                year = str(page.get("year") or page_name.rsplit("/", 1)[-1])
                break
        if year:
            header = (f"把「{page_name}」写进这些条目（只写这一年的模板；"
                      "要写全部年份请切到主模板，或点「全部提交」）")
            title = f"替换模板（{year}年）"
        else:
            header = "把模板写进这些条目（勾选后点下面那个按钮）"
            title = "替换模板"
        self.set_status(f"共{len(items)}个条目，勾选后点「替换选中条目的模板」")
        self._show_backlink_dialog({
            "backlinkTitle": title,
            "backlinkHeader": header,
            "backlinkAction": "替换选中条目的模板",
            "backlinkDone": "替换完成",
            "backlinkFail": "替换失败",
            "backlinks": items})

    # ------------------------------------------------------------ 链入页面修正

    def _show_backlink_dialog(self, result: Dict[str, Any]) -> None:
        dialog = QtWidgets.QDialog(self)
        dialog.setWindowTitle(str(result.get("backlinkTitle") or "修正链入页面"))
        layout = QtWidgets.QVBoxLayout(dialog)
        header = QtWidgets.QLabel(
            str(result.get("backlinkHeader")
                or f"把「{result.get('backlinkOld')}」的链入改到「{result.get('backlinkNew')}」"),
            dialog)
        layout.addWidget(header)
        # 文案可由后端指定（P主模板那条路是「把模板加进条目」而不是「替换链接」）
        action_text = str(result.get("backlinkAction") or "替换选中页面的链接")
        skip_note = str(result.get("backlinkSkipNote") or " —— 无法自动替换")
        labels = {"done": str(result.get("backlinkDone") or "替换完成"),
                  "failed": str(result.get("backlinkFail") or "替换失败")}
        listing = QtWidgets.QListWidget(dialog)
        for item in result.get("backlinks") or []:
            title = str(item.get("title"))
            count = int(item.get("count") or 0)
            can_fix = count > 0
            kind = str(item.get("kind") or "")
            is_cover = bool(item.get("cover"))
            detail = str(item.get("note") or f"{count}处{kind}")
            # 翻唱曲「加入本模板」默认不勾选（用户 2026-12-16）：翻唱曲目要不要把歌姬模板
            # 加进条目，逐条看过再勾；「改写模板 / 移除模板调用」仍然默认勾选（现成的调用
            # 该补 `*` / 该删还是要改）。
            default_unchecked = is_cover and kind == "加入本模板"
            entry = QtWidgets.QListWidgetItem(
                f"{title}（{detail}{'（翻唱）' if is_cover else ''}）"
                + ("" if can_fix else skip_note))
            entry.setData(QtCore.Qt.UserRole, title)
            # 年份页上替换模板时只写这一年份的调用（`calls`）；主模板 / 全量没有这一项
            calls = item.get("calls")
            if isinstance(calls, (list, tuple)) and calls:
                entry.setData(QtCore.Qt.UserRole + 1, [str(call) for call in calls])
            entry.setFlags(entry.flags() | QtCore.Qt.ItemIsUserCheckable)
            checked = can_fix and not default_unchecked
            entry.setCheckState(QtCore.Qt.Checked if checked else QtCore.Qt.Unchecked)
            if not can_fix:
                entry.setFlags(entry.flags() & ~QtCore.Qt.ItemIsEnabled)
            listing.addItem(entry)
        layout.addWidget(listing)
        # 逐页结果：一个条目一条，改完一条写一条（用户 2026-09-29 要求「一个条目一个条目的冒」）
        log = QtWidgets.QPlainTextEdit(dialog)
        log.setReadOnly(True)
        log.setMaximumHeight(96)
        log.setPlaceholderText("结果会一个条目一条写在这里（改完一条出现一条）")
        layout.addWidget(log)
        status = QtWidgets.QLabel(f"共{listing.count()}个链入页面，勾选后点「{action_text}」。",
                                  dialog)
        layout.addWidget(status)
        buttons = QtWidgets.QHBoxLayout()
        select_all = QtWidgets.QPushButton("全选", dialog)
        select_all.clicked.connect(lambda: _set_all_checks(listing, True))
        buttons.addWidget(select_all)
        select_none = QtWidgets.QPushButton("全不选", dialog)
        select_none.clicked.connect(lambda: _set_all_checks(listing, False))
        buttons.addWidget(select_none)
        buttons.addStretch(1)
        apply_button = QtWidgets.QPushButton(action_text, dialog)
        buttons.addWidget(apply_button)
        close_button = QtWidgets.QPushButton("关闭", dialog)
        close_button.clicked.connect(dialog.accept)
        buttons.addWidget(close_button)
        layout.addLayout(buttons)

        # 计数器必须放在**这里**：逐页回调 `_on_page_done` 与 `apply_fix` 是兄弟函数，
        # 以前 `counts` 写在 `apply_fix` 里 —— 兄弟函数看不到它，逐页回调每次都抛
        # `NameError: name 'counts' is not defined`（✓ 那几行照常写出来，计数却没加上），
        # 于是收尾写「成功 0 个」（用户 2026-10 报的）。
        counts = {"ok": 0, "failed": 0}

        def apply_fix() -> None:
            payload: List[Any] = []
            for row in range(listing.count()):
                item = listing.item(row)
                if item.checkState() != QtCore.Qt.Checked:
                    continue
                title = item.data(QtCore.Qt.UserRole)
                calls = item.data(QtCore.Qt.UserRole + 1)
                if isinstance(calls, (list, tuple)) and calls:
                    payload.append({"title": title, "calls": [str(call) for call in calls]})
                else:
                    payload.append(title)
            if not payload:
                status.setText("没有选中任何页面。")
                return
            apply_button.setEnabled(False)
            log.clear()
            counts["ok"] = counts["failed"] = 0
            progress = _PageProgress(_on_page_done)   # 工作线程 emit → 主线程写日志
            status.setText(f"正在处理{len(payload)}个页面…")
            self._run_background(
                lambda: self.api.fix_backlinks(json.dumps(payload, ensure_ascii=False),
                                               progress.page.emit),
                lambda res: _on_fixed(res, status, apply_button, log, counts, progress))

        def _on_page_done(item: Dict[str, Any]) -> None:
            """每处理完一页就写一条（成功打勾、失败打叉，都写清楚是哪个条目）。"""
            line = backlink_page_text(item)
            log.appendPlainText(line)
            self.notify(line, "ok" if item.get("ok") else "err")   # 右下角也弹一条
            if item.get("ok"):
                counts["ok"] += 1
            else:
                counts["failed"] += 1
            status.setText(f"已处理{counts['ok'] + counts['failed']}个"
                           f"（成功{counts['ok']}，未改动{counts['failed']}）…")

        def _on_fixed(res: Dict[str, Any], status_label: QtWidgets.QLabel,
                      button: QtWidgets.QPushButton, log_box: QtWidgets.QPlainTextEdit,
                      counter: Dict[str, int], watcher: "_PageProgress") -> None:
            button.setEnabled(True)
            try:
                watcher.page.disconnect()
            except TypeError:                        # 已经断开过（信号上没有连接）
                pass
            if not res or not res.get("ok"):
                status_label.setText(labels["failed"] + "："
                                     + str((res or {}).get("error") or "未知错误"))
                return
            # 结算以 worker 返回的 results 为准（兜底）：逐页回调是排队送到主线程的，
            # 万一条数不一致，也不能把界面上已经写出来的 ✓ 报成「成功 0 个」。
            results = res.get("results")
            if isinstance(results, list) and results:
                counter["ok"] = sum(1 for item in results if item.get("ok"))
                counter["failed"] = len(results) - counter["ok"]
            summary = f"{labels['done']}：成功{counter['ok']}个"
            if counter["failed"]:
                summary += f"，{counter['failed']}个未改动"
            log_box.appendPlainText(summary)
            status_label.setText(summary)
            self.notify(summary, "ok" if counter["ok"] else "warn")
            self._request_preview(silent=True)

        apply_button.clicked.connect(apply_fix)
        dialog.exec_()

    # ------------------------------------------------------------ 后台调用

    def _run_background(self, func, callback, silent: bool = False) -> None:
        """把慢调用丢到线程里；**回调在主线程执行**。

        ⚠️ 回调必须经 `CallbackRelay`（一个 QObject）转一手才会回到主线程：
        `worker.done` 直接连普通函数 / lambda 时，PyQt 按**直接调用**处理，
        回调还在工作线程里跑 —— 在那边碰控件是未定义行为。
        """
        worker = FunctionWorker(func, parent=self)
        self._workers.append(worker)

        def handle(result: Any) -> None:
            if worker in self._workers:
                self._workers.remove(worker)
            try:
                if silent:
                    callback(result, True)
                else:
                    callback(result)
            except TypeError:
                callback(result)

        relay = CallbackRelay(handle, parent=self)   # 父对象持有它，不会在排队投递前被回收
        worker.done.connect(relay.done)
        worker.finished.connect(worker.deleteLater)
        worker.start()


def _set_all_checks(listing: QtWidgets.QListWidget, checked: bool) -> None:
    for row in range(listing.count()):
        item = listing.item(row)
        if item.flags() & QtCore.Qt.ItemIsEnabled:
            item.setCheckState(QtCore.Qt.Checked if checked else QtCore.Qt.Unchecked)


# 预览右键菜单：WebEngine 自带的菜单由 Chromium 给出、文案是英文（PyQt5 没带
# `qtwebengine_zh_CN.qm`，只有 en / de / ru…），所以拿 Qt 拼好的菜单再把文案换成中文。
# 与 `theme.QT_EDIT_MENU_ZH` / `theme.QT_STANDARD_BUTTON_ZH` 同属一套「Qt 原文 → 中文」表
# （纪律写在 `theme.py` 那段注释里）：**键 = Qt 源码里的原文**，左边就是
# `QWebEnginePage.WebAction` 的 `action.text()` 原文（实测 Qt 5.15 / PyQt5 5.15）。
# 这里认不出的原文**原样返回**（菜单总得显示点什么），不像翻译器那样返回 `None`。
QT_PREVIEW_MENU_ZH = {
    "Back": "返回",
    "Forward": "前进",
    "Stop": "停止",
    "Reload": "重新载入",
    "Reload and Bypass Cache": "强制重新载入",
    "Cut": "剪切",
    "Copy": "复制",
    "Paste": "粘贴",
    "Paste and match style": "粘贴为纯文本",
    "Undo": "撤消",
    "Redo": "恢复",
    "Select all": "全选",
    "Unselect": "取消选择",
    "Open link in this window": "在本窗口打开链接",
    "Open link in new window": "在新窗口打开链接",
    "Open link in new tab": "在新标签页打开链接",
    "Open link in new background tab": "在后台标签页打开链接",
    "Copy link address": "复制链接地址",
    "Save link": "保存链接",
    "Copy image": "复制图片",
    "Copy image address": "复制图片地址",
    "Save image": "保存图片",
    "Copy media address": "复制媒体地址",
    "Save media": "保存媒体",
    "Show controls": "显示控件",
    "Loop": "循环播放",
    "Toggle Play/Pause": "播放 / 暂停",
    "Toggle Mute": "静音 / 取消静音",
    "Inspect": "检查元素",
    "Exit full screen": "退出全屏",
    "Close Page": "关闭页面",
    "Save page": "保存网页",
    "View page source": "查看网页源代码",
    "&Bold": "加粗",
    "&Italic": "斜体",
    "&Underline": "下划线",
}


def preview_menu_text(text: str) -> str:
    """右键菜单条目文案 → 中文（认不出的原样保留，`\\t快捷键` 那一截不动）。"""
    label, tab, shortcut = str(text or "").partition("\t")
    return QT_PREVIEW_MENU_ZH.get(label.strip(), label) + (tab + shortcut if tab else "")


def _preview_menu(page) -> Optional[QtWidgets.QMenu]:
    """让 Qt 按当前上下文拼好右键菜单（`createStandardContextMenu`），再把文案换成中文。

    用它比自己拼一份强：可编辑 / 链接 / 图片 / 视频各种上下文该出哪几条由 Qt 决定，
    启用状态也是对的；没有上下文数据时（还没右键过）它返回 None。
    """
    if page is None or not hasattr(page, "createStandardContextMenu"):
        return None
    try:
        menu = page.createStandardContextMenu()
    except Exception as error:                       # noqa: BLE001 - 包装层的怪问题别崩界面
        logging.warning("取网页右键菜单失败：%s", error)
        return None
    if menu is None:
        return None
    for action in menu.actions():
        action.setText(preview_menu_text(action.text()))
    if not menu.actions():                           # 空菜单（认不出上下文）就别弹了
        menu.deleteLater()
        return None
    return menu


def _install_preview_menu(view) -> None:
    """把预览的右键菜单换成中文那份（WebEngine 默认菜单是英文）。

    用 `Qt.CustomContextMenu` 截下右键事件 —— 设了它之后 `QWebEngineView` 自己那套
    英文菜单就不会弹出（见 `QWidget::event` 对 ContextMenu 的处理），由我们负责弹。
    界面语言是英文（`lang: en`）时什么都不做：直接用内核自带的英文菜单，与 Qt 翻译一条路子。
    任何异常都不往外抛：最坏就是右键没反应，用户还能用「在浏览器里打开预览」。
    """
    language = theme.ui_language()
    if language and not language.startswith("zh"):
        return

    def show(pos) -> None:
        try:
            menu = _preview_menu(view.page())
            if menu is None:
                return
            menu.exec_(view.mapToGlobal(pos))
            menu.deleteLater()                       # createStandardContextMenu 给的菜单归我们删
        except RuntimeError:
            pass                                     # 菜单已经随关闭被 Qt 删掉了
        except Exception as error:                   # noqa: BLE001 - 槽里不能往外抛
            logging.warning("弹出预览右键菜单失败：%s", error)

    view.setContextMenuPolicy(QtCore.Qt.CustomContextMenu)
    view.customContextMenuRequested.connect(show)


def _preview_page_class(qt_webengine):
    """预览用的 `QWebEnginePage` 子类：用户点链接时按 `preview_link_action()` 分流。"""

    class _PreviewPage(qt_webengine.QWebEnginePage):
        def __init__(self, parent=None):
            super().__init__(parent)
            self._origin = ""

        def set_origin(self, origin: str) -> None:
            self._origin = str(origin or "")

        def acceptNavigationRequest(self, url, nav_type, is_main_frame):
            try:
                target = url.toString()
            except Exception:                    # noqa: BLE001 - 槽里不往外抛
                return True
            try:
                link_clicked = (nav_type
                                == qt_webengine.QWebEnginePage.NavigationTypeLinkClicked)
            except Exception:                    # noqa: BLE001
                link_clicked = False
            if not link_clicked:
                return True                      # setHtml / runJavaScript / 自动跳转都放行
            action = preview_link_action(target, self._origin)
            if action == "browser":
                try:
                    QtGui.QDesktopServices.openUrl(QtCore.QUrl(target))
                except Exception as error:       # noqa: BLE001
                    logging.warning("用浏览器打开预览链接失败（%s）：%s", target, error)
                return False                     # 别在预览里跳走
            if action == "in_page":
                return True
            return False                         # javascript: / data: 之类不理

    return _PreviewPage


def _create_preview_view(parent: QtWidgets.QWidget):
    """有 QtWebEngine 就用它渲染预览，没有就返回 None（界面给「在浏览器里打开预览」）。

    VOCAWIKI_NO_WEBENGINE=1 时也返回 None：无头环境（单测 / CI）里别去起浏览器内核。
    """
    if os.environ.get("VOCAWIKI_NO_WEBENGINE"):
        return None
    try:
        from PyQt5 import QtWebEngineWidgets
    except ImportError:
        logging.warning("未安装PyQtWebEngine，提交预览改用系统浏览器打开。")
        return None
    view = QtWebEngineWidgets.QWebEngineView(parent)
    try:
        view.setPage(_preview_page_class(QtWebEngineWidgets)(view))
    except Exception as error:               # noqa: BLE001 - 换页面失败也要能预览
        logging.warning("预览链接拦截没装上（%s），仍按默认方式预览", error)
    _install_preview_menu(view)
    return view
