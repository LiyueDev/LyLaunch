"""Markdown 文件的读取与保存：编码 / 换行 / 原子写 / 外部改动快照。

为什么要单独一层：
1. 用户手里的 .md 来自各种编辑器——UTF-8、UTF-8 BOM、GBK 都常见；读错编码
   就是满屏乱码，而不能"猜个大概"就写回去（会把别人的文件改坏）。
2. Windows 上直接 open(..., "w") 覆盖写，写到一半崩了就只剩半截文件；
   这里一律先写同目录临时文件再 os.replace()，要么全换、要么不动。
3. 保存时必须**按原编码、原换行符**回写，否则 git diff 会整篇变红。

模块内不用 dataclass（插件入口目录会被 exec_module 动态加载，见 plugins/_README.md）。
"""

from __future__ import annotations

import codecs
import hashlib
import os
import tempfile
from pathlib import Path

# 超过这个大小直接拒绝：md 文档到这个体量已经该用别的编辑器了
MAX_OPEN_BYTES = 10 * 1024 * 1024
# 超过这个大小只给看、不给改：分栏预览的排版开销会明显卡顿
READONLY_BYTES = 2 * 1024 * 1024

_ENCODINGS = ("utf-8", "gb18030")


def _decode(data: bytes) -> tuple[str, str, bool]:
    """字节 → (文本, 编码名, 是否带 BOM)。优先 UTF-8，再退中文 Windows 的 GB18030。"""
    if data.startswith(codecs.BOM_UTF8):
        try:
            return data[len(codecs.BOM_UTF8):].decode("utf-8"), "utf-8", True
        except UnicodeDecodeError:
            pass
    for enc in _ENCODINGS:
        try:
            text = data.decode(enc)
        except UnicodeDecodeError:
            continue
        # GB18030 几乎能解任何字节串；解出替换符说明本来就不是它
        if "\ufffd" in text:
            continue
        return text, enc, False
    return data.decode("utf-8", "replace"), "utf-8", False


def _detect_newline(text: str) -> str:
    crlf = text.count("\r\n")
    lf = text.count("\n") - crlf
    cr = text.count("\r") - crlf
    if crlf and crlf >= lf and crlf >= cr:
        return "\r\n"
    if cr and cr > lf:
        return "\r"
    return "\n"


def newline_label(nl: str) -> str:
    return {"\r\n": "CRLF", "\n": "LF", "\r": "CR"}.get(nl, "LF")


class MdDoc:
    """一份已打开的 Markdown 文件（内存里的文本统一用 \\n）。"""

    def __init__(self, path: Path, text: str, encoding: str, newline: str,
                 bom: bool, mtime: float, size: int) -> None:
        self.path = path
        self.text = text
        self.encoding = encoding
        self.newline = newline
        self.bom = bom
        self.mtime = mtime
        self.size = size
        self.saved_at = 0.0

    # ---------- 读取 ----------
    @classmethod
    def load(cls, path: str | os.PathLike) -> "MdDoc":
        p = Path(path)
        st = p.stat()
        if st.st_size > MAX_OPEN_BYTES:
            raise ValueError(
                f"文件 {st.st_size / 1048576:.1f} MB，超过 {MAX_OPEN_BYTES // 1048576} MB 上限。\n"
                "Markdown 阅读器只处理笔记类文档，这个体量请用专用编辑器。")
        raw = p.read_bytes()
        text, encoding, bom = _decode(raw)
        newline = _detect_newline(text)
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        doc = cls(p, normalized, encoding, newline, bom, st.st_mtime, st.st_size)
        return doc

    @property
    def too_large_to_edit(self) -> bool:
        return self.size > READONLY_BYTES

    @property
    def readonly(self) -> bool:
        """只读属性 / 大小超限 / 没有写权限，都算不能直接保存。"""
        if self.too_large_to_edit:
            return True
        try:
            return not os.access(self.path, os.W_OK)
        except OSError:
            return True

    # ---------- 保存 ----------
    def encode(self, text: str, encoding: str | None = None) -> bytes:
        enc = encoding or self.encoding
        body = text
        if self.newline != "\n":
            body = body.replace("\n", self.newline)
        raw = body.encode(enc)
        if self.bom:
            raw = codecs.BOM_UTF8 + raw
        return raw

    def save(self, text: str, encoding: str | None = None) -> None:
        """原子写回原文件：同目录临时文件 → os.replace()。"""
        raw = self.encode(text, encoding)
        self._atomic_write(self.path, raw)
        st = self.path.stat()
        self.text = text
        self.size = st.st_size
        self.mtime = st.st_mtime
        self.saved_at = st.st_mtime
        if encoding:
            self.encoding = encoding

    @staticmethod
    def _atomic_write(path: Path, raw: bytes) -> None:
        fd, tmp = tempfile.mkstemp(prefix=".lylaunch-md-", dir=str(path.parent))
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def save_as(self, new_path: str | os.PathLike, text: str,
                encoding: str | None = None) -> None:
        p = Path(new_path)
        raw = self.encode(text, encoding)
        self._atomic_write(p, raw)
        st = p.stat()
        self.path = p
        self.text = text
        self.size = st.st_size
        self.mtime = st.st_mtime
        self.saved_at = st.st_mtime
        if encoding:
            self.encoding = encoding
            self.bom = bool(self.bom or False)

    # ---------- 外部改动 ----------
    def changed_on_disk(self) -> bool:
        try:
            st = self.path.stat()
        except OSError:
            return False
        return abs(st.st_mtime - self.mtime) > 1e-6 or st.st_size != self.size

    @staticmethod
    def fingerprint(text: str) -> str:
        return hashlib.sha1(text.encode("utf-8", "replace")).hexdigest()
