"""Markdown 阅读器 · 插件入口。

两条入口：
1. 双击 .md：主程序解析 `--open`，经单实例把路径转给本插件，`query` 就是文件路径；
2. 首页插件瓦片 / 搜索命中共：`query` 为空（或用户把路径粘进了搜索框）。

主窗口按 plugins/_README.md 的头号红线走：模块级单例 + `show()` + `WA_DeleteOnClose`，
绝不用 `dlg.exec()`——否则整个启动器的热键与浮窗都会被锁死。
"""

from __future__ import annotations

import os

from PySide6.QtCore import Qt

from lylaunch.plugins.base import PluginBase

_MD_SUFFIXES = (".md", ".markdown")
_DLG = None


def _dbg_print(*args, **kwargs) -> None:
    """调试输出开关；正式包保持空实现。"""
    pass


def _paths_from_query(query: str) -> list[str]:
    """搜索框里可能是多行路径；只认真实存在且是 Markdown 的文件。"""
    out: list[str] = []
    for part in (query or "").splitlines():
        p = part.strip().strip('"')
        if p and p.lower().endswith(_MD_SUFFIXES) and os.path.isfile(p):
            out.append(p)
    return out


def _open_nonmodal(api, settings, paths: list[str]) -> None:
    """非模态打开（重复调用只复用窗口并追加文件）。"""
    global _DLG
    if _DLG is not None:
        try:
            if paths:
                _DLG.open_paths(paths)
            _DLG.show()
            _DLG.raise_()
            _DLG.activateWindow()
            return
        except RuntimeError:
            _DLG = None      # 底层对象已销毁

    from mdv_window import ViewerWindow      # 插件目录在 sys.path 里，直接 import

    dlg = ViewerWindow(api, settings, paths)
    dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)

    def _cleared(_obj=None) -> None:
        # destroyed 时 C++ 对象已没了，这里只许清引用
        global _DLG
        _DLG = None

    dlg.destroyed.connect(_cleared)
    _DLG = dlg
    dlg.show()
    dlg.raise_()
    dlg.activateWindow()
    _dbg_print(f"[md_viewer] 打开窗口，{len(paths)} 个文件")


class Plugin(PluginBase):
    def on_load(self) -> None:
        _dbg_print(f"[md_viewer] 已加载 v{self.ctx.manifest.version}")
        self._sync_assoc()

    def on_unload(self) -> None:
        # 不动注册表：ProgID 还在、命令还指向本程序时，用户双击 .md 仍能打开；
        # 悄悄删掉反而会让「已设为默认」的那台机器双击变成"什么都不发生"。
        # 真要清理，走卸载程序（installer 里删 HKCU\Software\Classes\LyLaunch.Markdown）。
        _dbg_print("[md_viewer] 已卸载")

    def on_execute(self, query: str = "") -> None:
        _open_nonmodal(self.ctx.api, self.ctx.settings, _paths_from_query(query))

    # ---------- 关联自愈 ----------
    def _sync_assoc(self) -> None:
        """启动时把 `.md` 关联对齐到当前 exe（幂等）。

        默认开启（`plugin.json` 的 `assoc_enabled: true`）：装好就能双击 `.md`。
        用户自己关掉后这里不再碰注册表。命令里记的是绝对路径，程序搬家或升级换
        目录后不重写就会指向旧文件，表现为"双击 .md 什么都不发生"。
        """
        try:
            if not self.ctx.api.settings_get("assoc_enabled", True):
                return
            import mdv_assoc as assoc
            if assoc.is_registered() and assoc.stored_command() == assoc.app_command():
                return
            ok, _message, backup = assoc.register()
            if not ok:
                return
            old = self.ctx.api.settings_get("assoc_backup", {}) or {}
            # 首次登记时若 `.md` 本来没有默认值、是我们补的，这条信息要留住：
            # 重新登记后 `.md` 已等于自己的 ProgID，新备份会误报"没改过"。
            if old.get("wrote_md_default") and not backup.get("wrote_md_default"):
                backup["wrote_md_default"] = True
                backup["md_default_before"] = old.get("md_default_before", "")
            self.ctx.api.settings_set("assoc_backup", backup)
        except Exception as exc:
            _dbg_print(f"[md_viewer] 关联自愈失败：{exc}")
