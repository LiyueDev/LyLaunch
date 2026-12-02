"""Markdown → Qt 富文本可用的 HTML。

三层：
1. **解析**：markdown-it-py（CommonMark + 表格 + 删除线）。它是纯 Python，
   插件又是运行时 exec_module 加载的，所以打包必须在 spec 里显式 collect —— 
   见 requirements.txt 与 LiyTools.spec 的注释。
2. **裁剪**：Qt 的富文本只认 HTML/CSS 的一个子集，而且会执行部分属性。这里用
   白名单再过一遍：非白名单标签丢掉、事件属性丢弃、`javascript:` 链接去掉、
   网络图片换成一行占位文字（QTextBrowser 不会去联网抓图，留着就是破图标）。
3. **装配**：注入 CSS、给标题打锚点、抽大纲（h1–h3）。

不引 QtWebEngine：它能把"真浏览器"搬进来，但包体 +100MB 起步，且与
PyInstaller 的坑本项目已经踩过，不值当。
"""

from __future__ import annotations

import html as _html
import re
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlparse

try:
    from markdown_it import MarkdownIt
except Exception:      # 装机版漏收依赖时兜底：至少能看，不要整个插件打不开
    MarkdownIt = None


# Qt 富文本不认 `max-width` / 百分比宽度：图会按原始像素铺开，把版面撑破。
# 所以本地图片自己量尺寸，超过这个值就按比例缩到它（阅读栏再宽也够看）。
_MAX_IMG_WIDTH = 720


# ── 样式：Qt 富文本子集（不要用 flex / grid / 伪元素）────────────────
_CSS = """
body { font-family: "Microsoft YaHei UI", "Microsoft YaHei", "Segoe UI", sans-serif;
       font-size: 14px; color: #161C28; line-height: 182%; margin: 0; }
h1 { font-size: 24px; font-weight: 600; color: #161C28; margin: 6px 0 14px 0; }
h2 { font-size: 19px; font-weight: 600; color: #161C28; margin: 22px 0 10px 0; }
h3 { font-size: 16px; font-weight: 600; color: #161C28; margin: 18px 0 8px 0; }
h4 { font-size: 15px; font-weight: 600; color: #3D4450; margin: 14px 0 6px 0; }
h5, h6 { font-size: 14px; font-weight: 600; color: #3D4450; margin: 12px 0 4px 0; }
p { margin: 8px 0; }
ul, ol { margin: 8px 0 8px 0; }
li { margin: 3px 0; }
a { color: #2F6BEE; text-decoration: none; }
strong { font-weight: 600; }
del { color: #5F6570; }
s { color: #5F6570; }
blockquote { margin: 10px 0; padding: 2px 0 2px 12px; border-left: 3px solid #C3D3EE;
             color: #5F6570; }
code { font-family: "Cascadia Mono", "Consolas", monospace; font-size: 13px;
       background: #F2F6FD; color: #2359D6; }
pre { background: #F8FBFF; border: 1px solid #E5EDFA; padding: 12px 14px;
      white-space: pre-wrap; margin: 10px 0; }
pre code { background: transparent; color: #161C28; font-size: 12.5px; }
table { border-collapse: collapse; margin: 12px 0; }
th { background: #F2F6FD; border: 1px solid #D8E3F5; padding: 6px 10px;
     font-weight: 600; color: #161C28; }
td { border: 1px solid #D8E3F5; padding: 6px 10px; }
hr { border: none; border-top: 1px solid #D8E3F5; margin: 16px 0; }
img { max-width: 100%; }
p.imgnote { color: #5F6570; font-size: 12px; background: #F2F6FD; padding: 6px 10px; }
"""

# ── 白名单 ────────────────────────────────────────────────────────
_ALLOWED_TAGS = {
    "p", "h1", "h2", "h3", "h4", "h5", "h6", "ul", "ol", "li", "blockquote",
    "pre", "code", "table", "thead", "tbody", "tr", "th", "td", "strong", "em",
    "del", "s", "a", "img", "hr", "br", "span", "sup", "sub", "div",
}
_VOID_TAGS = {"br", "hr", "img"}
# 这些标签连同内容一起丢掉（脚本写进来的样式/脚本/表单都别进文档）
_DROP_TAGS = {
    "script", "style", "iframe", "object", "embed", "form", "input", "button",
    "svg", "math", "video", "audio", "template", "noscript", "link", "meta",
}
_ALLOWED_ATTRS = {
    "a": {"href", "title", "name"},
    "img": {"src", "alt", "title", "width", "height"},
    "td": {"align", "colspan", "rowspan", "width"},
    "th": {"align", "colspan", "rowspan", "width"},
    "code": {"class"},
    "pre": {"class"},
    "ol": {"start"},
    "p": {"align"},
    "div": {"align"},
    "h1": {"align"},
    "h2": {"align"},
    "h3": {"align"},
    "h4": {"align"},
    "h5": {"align"},
    "h6": {"align"},
}
_ALIGN_OK = {"left", "right", "center", "justify"}
_NUM_ATTRS = {"colspan", "rowspan", "width", "height"}


def _image_size(path: Path) -> tuple[int, int] | None:
    """读 PNG / JPEG / GIF 的像素尺寸（只读文件头，不解码整张图）。

    不 import Qt：渲染层保持纯 Python，冒烟测试才能脱离 QApplication 跑。
    认不出的格式返回 None，调用方就按作者写的宽高来。
    """
    try:
        with open(path, "rb") as f:
            head = f.read(64 * 1024)
    except OSError:
        return None
    try:
        if head[:8] == b"\x89PNG\r\n\x1a\n":
            return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")
        if head[:6] in (b"GIF87a", b"GIF89a"):
            return int.from_bytes(head[6:8], "little"), int.from_bytes(head[8:10], "little")
        if head[:2] == b"\xff\xd8":
            i = 2
            while i + 9 < len(head):
                if head[i] != 0xFF:
                    i += 1
                    continue
                marker = head[i + 1]
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                              0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    h = int.from_bytes(head[i + 5:i + 7], "big")
                    w = int.from_bytes(head[i + 7:i + 9], "big")
                    return w, h
                seg = int.from_bytes(head[i + 2:i + 4], "big")
                if seg <= 0:
                    return None
                i += 2 + seg
    except (IndexError, ValueError):
        return None
    return None


class _QtHtmlSanitizer(HTMLParser):
    """把 markdown-it 的输出裁成 Qt 能安心吃的样子。"""

    def __init__(self, base_dir: str = "") -> None:
        super().__init__(convert_charrefs=True)
        self.out: list[str] = []
        self._drop_depth = 0
        self.base_dir = base_dir

    # ---------- 标签 ----------
    def handle_starttag(self, tag: str, attrs) -> None:  # noqa: N802
        if tag in _DROP_TAGS:
            self._drop_depth += 1
            return
        if self._drop_depth or tag not in _ALLOWED_TAGS:
            return
        if tag == "img":
            self._emit_img(attrs)
            return
        self.out.append("<" + tag + self._attrs(tag, attrs) + ">")

    def handle_startendtag(self, tag: str, attrs) -> None:  # noqa: N802
        if tag in _DROP_TAGS or self._drop_depth:
            return
        if tag == "img":
            self._emit_img(attrs)
        elif tag in _ALLOWED_TAGS:
            self.out.append("<" + tag + self._attrs(tag, attrs) + ">")

    def handle_endtag(self, tag: str) -> None:  # noqa: N802
        if tag in _DROP_TAGS:
            if self._drop_depth:
                self._drop_depth -= 1
            return
        if self._drop_depth or tag not in _ALLOWED_TAGS or tag in _VOID_TAGS:
            return
        self.out.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if self._drop_depth or not data:
            return
        self.out.append(_html.escape(data, quote=False))

    # ---------- 属性 ----------
    @staticmethod
    def _attrs(tag: str, attrs) -> str:
        allow = _ALLOWED_ATTRS.get(tag, set())
        parts: list[str] = []
        for name, value in attrs:
            low = (name or "").lower()
            if low not in allow or value is None:
                continue
            val = str(value)
            if low == "href":
                if val.strip().lower().startswith(("javascript:", "data:", "vbscript:")):
                    continue
            elif low == "src":
                low_src = val.strip().lower()
                if low_src.startswith(("javascript:", "vbscript:", "data:")):
                    continue
            elif low == "align":
                if val.lower() not in _ALIGN_OK:
                    continue
            elif low in _NUM_ATTRS:
                # 只收纯数字（可带 %），避免 `width="100%\" onerror=..."` 这类拼接
                if not re.match(r"^\d{1,4}%?$", val.strip()):
                    continue
                val = val.strip()
            elif low == "class":
                if tag in ("code", "pre") and not re.match(r"^language-[\w+#.-]+$", val):
                    continue
            parts.append(f' {low}="{_html.escape(val, quote=True)}"')
        return "".join(parts)

    def _local_image_path(self, src: str) -> Path | None:
        """把 md 里的相对/绝对路径换成真实文件路径；网络与 data: 一律不管。"""
        if not src or re.match(r"^[a-zA-Z][\w+.-]*://", src):
            return None
        if src.startswith("file:"):
            path = unquote(urlparse(src).path).lstrip("/")
            return Path(path) if path else None
        cleaned = unquote(src.split("#", 1)[0].split("?", 1)[0])
        p = Path(cleaned)
        if p.is_absolute():
            return p
        return Path(self.base_dir) / p if self.base_dir else None

    def _emit_img(self, attrs) -> None:
        data = {str(k).lower(): (str(v) if v is not None else "") for k, v in attrs}
        src = data.get("src", "").strip()
        alt = data.get("alt", "").strip() or "图片"
        if not src:
            return
        if src.lower().startswith(("http://", "https://")):
            # QTextBrowser 不联网：留个占位，别让用户盯一个破图标
            self.out.append(
                f'<p class="imgnote">🖼 网络图片未加载：{_html.escape(alt)}'
                f'<br>{_html.escape(src)}</p>')
            return

        width_attr = data.get("width", "").strip()
        height_attr = data.get("height", "").strip()
        natural = None
        path = self._local_image_path(src)
        if path is not None and path.is_file():
            natural = _image_size(path)

        width = 0
        if width_attr.endswith("%"):
            # 百分比在 Qt 里无效：当作「铺满阅读栏」，但别把 96px 的小图标放大糊掉
            width = min(natural[0], _MAX_IMG_WIDTH) if natural else _MAX_IMG_WIDTH
        elif width_attr.isdigit():
            width = int(width_attr)
        elif natural:
            width = natural[0]
        if width:
            width = min(width, _MAX_IMG_WIDTH)      # 再大就撑破版面了

        extra = ""
        if width:
            extra += f' width="{width}"'
            if height_attr.isdigit() and width_attr and not width_attr.endswith("%"):
                extra += f' height="{int(height_attr)}"'     # 作者两个都写了才照抄
            elif natural and natural[0] > width:
                extra += f' height="{max(1, round(natural[1] * width / natural[0]))}"'
        title = data.get("title", "").strip()
        if title:
            extra += f' title="{_html.escape(title, quote=True)}"'
        self.out.append(
            f'<img src="{_html.escape(src, quote=True)}" '
            f'alt="{_html.escape(alt, quote=True)}"{extra}>')


def _sanitize(fragment: str, base_dir: str = "") -> str:
    parser = _QtHtmlSanitizer(base_dir)
    try:
        parser.feed(fragment or "")
        parser.close()
    except Exception:
        # 解析器自己出问题时宁可给纯文本，也不要把原始 HTML 丢进富文本控件
        return "<pre>" + _html.escape(fragment or "") + "</pre>"
    return "".join(parser.out)


# ── 预处理：任务列表 + LaTeX 近似 ─────────────────────────────────
_TASK = re.compile(r"^(\s*[-*+]\s+)\[([ xX])\]\s+")


def _preprocess(md: str) -> str:
    lines = []
    for line in md.split("\n"):
        m = _TASK.match(line)
        if m:
            box = "☑" if m.group(2).lower() == "x" else "☐"
            line = f"{m.group(1)}{box} " + line[m.end():]
        lines.append(line)
    text = "\n".join(lines)
    if "$" in text or "\\begin{" in text:
        try:
            from lylaunch.doc_core.md_render import latex_to_unicode
            text = _wrap_inline_math(text, latex_to_unicode)
        except Exception:
            pass
    return text


_MATH_SPAN = re.compile(r"(\$\$.+?\$\$|\$[^$\n]+?\$)", re.S)
_MATH_ENV = re.compile(r"\\begin\{([a-zA-Z*]+)\}.*?\\end\{\1\}", re.S)


def _wrap_inline_math(text: str, convert) -> str:
    def one(m) -> str:
        raw = m.group(0).strip("$")
        try:
            return convert(raw)
        except Exception:
            return m.group(0)
    text = _MATH_ENV.sub(lambda m: _wrap(convert, m.group(0)), text)
    return _MATH_SPAN.sub(one, text)


def _wrap(convert, raw: str) -> str:
    try:
        return convert(raw)
    except Exception:
        return raw


# ── 标题锚点 / 大纲 ───────────────────────────────────────────────
_HEADING_RE = re.compile(r"<h([1-6])>(.*?)</h\1>", re.S)
_TAG_RE = re.compile(r"<[^>]+>")


def _slug(text: str) -> str:
    plain = _html.unescape(_TAG_RE.sub("", text)).strip().lower()
    plain = re.sub(r"[^\w\u4e00-\u9fff\- ]+", "", plain)
    plain = re.sub(r"\s+", "-", plain).strip("-")
    return plain[:80]


def scan_outline(md: str) -> list[dict]:
    """从源码扫 h1–h3 与行号（跳过围栏代码块里的 # 注释）。"""
    out: list[dict] = []
    in_fence = False
    for idx, line in enumerate(md.split("\n")):
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        m = re.match(r"^(#{1,3})\s+(.+?)\s*#*$", stripped)
        if m:
            out.append({"level": len(m.group(1)), "text": m.group(2).strip(), "line": idx})
    return out


def _decorate_headings(body: str, outline: list[dict]) -> tuple[str, list[dict]]:
    """给每个标题打 <a name>，同时把大纲对上锚点。"""
    items = list(outline)
    counter = 0

    def repl(m) -> str:
        nonlocal counter
        level, inner = m.group(1), m.group(2)
        name = ""
        if counter < len(items):
            name = _slug(_TAG_RE.sub("", inner)) or f"h{counter + 1}"
            items[counter]["anchor"] = name
            counter += 1
        anchor = f'<a name="{_html.escape(name, quote=True)}"></a>' if name else ""
        return f"<h{level}>{anchor}{inner}</h{level}>"

    return _HEADING_RE.sub(repl, body), items


def _first_heading_text(body: str) -> str:
    m = re.search(r"<h1>(.*?)</h1>", body, re.S)
    if not m:
        return ""
    return _html.unescape(_TAG_RE.sub("", m.group(1))).strip()


class RenderResult:
    """渲染结果（普通类：插件入口目录禁 @dataclass）。"""

    def __init__(self, html: str, outline: list[dict], title: str, degraded: bool) -> None:
        self.html = html
        self.outline = outline
        self.title = title
        self.degraded = degraded


def _fallback_body(md: str) -> str:
    """markdown-it 缺失时的兜底：借用主程序文档识别那套渲染器。"""
    try:
        from lylaunch.doc_core.md_render import md_to_body
        return md_to_body(md)
    except Exception:
        return "<pre>" + _html.escape(md) + "</pre>"


# 正文栏宽由窗口层控制（QTextBrowser 的 viewport 左右留白，见 mdv_window._ColumnBrowser）：
# Qt 富文本没有 max-width，用居中表格兜会被"内嵌表格"这个坑打回原形。


def render(md: str, title_hint: str = "", base_dir: str = "") -> RenderResult:
    """Markdown → (完整 HTML, 大纲, 标题)。

    `base_dir` 用来定位文档里的相对图片路径（量尺寸、按比例缩），
    不传就只按作者写的宽高渲染。
    """
    source = md or ""
    outline = scan_outline(source)
    degraded = MarkdownIt is None
    if degraded:
        body = _fallback_body(source)
    else:
        parser = MarkdownIt("commonmark", {"html": True, "linkify": False})
        parser.enable("table")
        parser.enable("strikethrough")
        body = parser.render(_preprocess(source))
    body = _sanitize(body, base_dir)
    body, outline = _decorate_headings(body, outline)
    title = _first_heading_text(body) or title_hint
    doc = (
        "<html><head><meta charset=\"utf-8\"><style>" + _CSS + "</style></head>"
        "<body>" + body + "</body></html>"
    )
    return RenderResult(doc, outline, title, degraded)
