"""`.md` 文件关联：注册 / 撤销 / 探测（只动 HKCU，不碰 UserChoice）。

Windows 的规矩（照实说，不绕）：
- 右键「打开方式 → 始终使用」写的是 `HKCU\\...\\FileExts\\.md\\UserChoice`，
  带一个基于路径/用户 SID 的哈希，**微软没有公开 API**，程序写不进去。
- 能合法做的是：注册自己的 ProgID（`LyLaunch.Markdown`）并把它挂进
  `HKCU\\Software\\Classes\\.md\\OpenWithProgids`。这样 LyLaunch 一定出现在
  右键「打开方式」列表里；用户勾一次"始终"由系统自己记，稳定且不会被更新冲掉。
- 所以本模块最后一步是拉起系统那个「你要如何打开这个文件？」对话框，而不是
  假装"我已设为默认"。

只写 HKCU：不需要管理员权限，也不影响其他用户。
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import tempfile
import winreg
from pathlib import Path

PROGID = "LyLaunch.Markdown"
FRIENDLY = "LyLaunch Markdown 文档"
_MD_KEY = r"Software\Classes\.md"
_PROGID_KEY = rf"Software\Classes\{PROGID}"
_USERCHOICE_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\.md\UserChoice"


# ---------- 当前运行形态 ----------
def is_dev() -> bool:
    """源码态（python main.py）还是装机态。开发态关联指向 pythonw + main.py。"""
    return not bool(getattr(sys, "frozen", False))


def app_exe() -> str:
    if not is_dev():
        return sys.executable
    return str(Path(sys.executable).with_name("pythonw.exe"))


def app_command() -> str:
    """写进注册表的命令行模板（`%1` 由 shell 替换成被双击的文件）。"""
    if not is_dev():
        return f'"{app_exe()}" --open "%1"'
    script = Path(sys.argv[0]).resolve()
    return f'"{app_exe()}" "{script}" --open "%1"'


def display_command() -> str:
    return app_command().replace("%1", "<文件>")


# ---------- 探测 ----------
def is_registered() -> bool:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _PROGID_KEY, 0, winreg.KEY_READ):
            return True
    except OSError:
        return False


def current_md_default() -> str:
    """`.md` 在 HKCU 里的默认 ProgID（空串 = 没设，通常意味着由 UserChoice 决定）。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _MD_KEY, 0, winreg.KEY_READ) as k:
            try:
                value, _kind = winreg.QueryValueEx(k, "")
                return str(value or "")
            except FileNotFoundError:
                return ""
    except OSError:
        return ""


def user_choice_progid() -> str:
    """用户在「打开方式 → 始终」里点过的 ProgID。

    Windows 把它锁在 UserChoice 里（带哈希，程序写不进去），优先级高于
    `Software\\Classes\\.md` 的默认值 —— 只要它在、且不是我们，双击就不会进这里。
    """
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _USERCHOICE_KEY, 0,
                            winreg.KEY_READ) as k:
            try:
                value, _kind = winreg.QueryValueEx(k, "ProgId")
                return str(value or "")
            except FileNotFoundError:
                return ""
    except OSError:
        return ""


def is_default_effective() -> bool:
    """双击 `.md` 现在是不是真的落到本程序上。"""
    locked = user_choice_progid()
    if locked:
        return locked.lower() == PROGID.lower()
    return current_md_default().lower() == PROGID.lower()


def _notify_shell() -> None:
    """告诉资源管理器「关联变了」。

    不通知的话，改完注册表后当前会话里的 ShellExecute 还按老缓存走：
    双击 .md 会弹出「找不到应用程序」，或者仍然打开旧程序。
    SHCNE_ASSOCCHANGED = 0x08000000，SHCNF_IDLIST = 0。
    """
    try:
        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0, None, None)
    except Exception:
        pass


def stored_command() -> str:
    """ProgID 里现在写的命令行（没登记返回空串）。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            _PROGID_KEY + r"\shell\open\command", 0,
                            winreg.KEY_READ) as k:
            return str(winreg.QueryValueEx(k, "")[0] or "")
    except OSError:
        return ""


# ---------- 注册 ----------
def register() -> tuple[bool, str, dict]:
    """写入 ProgID + OpenWithProgids。返回 (成功, 说明, 备份信息)。"""
    backup: dict = {}
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _PROGID_KEY, 0,
                                winreg.KEY_WRITE) as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, FRIENDLY)
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _PROGID_KEY + r"\DefaultIcon", 0,
                                winreg.KEY_WRITE) as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, f'"{app_exe()}",0')
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER,
                                _PROGID_KEY + r"\shell\open\command", 0,
                                winreg.KEY_WRITE) as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, app_command())
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _MD_KEY + r"\OpenWithProgids", 0,
                                winreg.KEY_WRITE) as k:
            winreg.SetValueEx(k, PROGID, 0, winreg.REG_NONE, b"")
    except OSError as exc:
        return False, f"写注册表失败：{exc}", backup

    # `.md` 完全没有默认 ProgID 时顺手补一个；有就绝对不动（那是用户/别家的选择）
    try:
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, _MD_KEY, 0,
                                winreg.KEY_READ | winreg.KEY_WRITE) as k:
            try:
                old, _kind = winreg.QueryValueEx(k, "")
            except FileNotFoundError:
                old = ""
            backup["md_default_before"] = str(old or "")
            if not old:
                winreg.SetValueEx(k, "", 0, winreg.REG_SZ, PROGID)
                backup["wrote_md_default"] = True
            else:
                backup["wrote_md_default"] = False
    except OSError as exc:
        return False, f"写 .md 默认值失败：{exc}", backup

    _notify_shell()
    return True, "已登记：双击 .md 会进这里（系统里另有默认程序时需在「打开方式」里选一次）。", backup


def unregister(backup: dict | None = None) -> tuple[bool, str]:
    """删除 ProgID 与 OpenWithProgids 项；必要时恢复当初被我们改掉的默认值。"""
    ok = True
    try:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _MD_KEY + r"\OpenWithProgids", 0,
                                winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, PROGID)
        except FileNotFoundError:
            pass
        except OSError:
            ok = False
        _delete_tree(winreg.HKEY_CURRENT_USER, _PROGID_KEY)

        info = backup or {}
        # 两种情况要收拾 `.md` 的默认值：①登记时是我们补的（有备份）；
        # ②默认值现在指着本 ProgID——再留着就是指向一个刚被删掉的 ProgID，
        # 双击 .md 会"什么都不发生"，比没有关联更糟。
        if info.get("wrote_md_default") or current_md_default() == PROGID:
            before = str(info.get("md_default_before") or "")
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _MD_KEY, 0,
                                winreg.KEY_SET_VALUE | winreg.KEY_READ) as k:
                if before:
                    winreg.SetValueEx(k, "", 0, winreg.REG_SZ, before)
                else:
                    try:
                        winreg.DeleteValue(k, "")
                    except FileNotFoundError:
                        pass
    except OSError as exc:
        return False, f"清理注册表失败：{exc}"
    _notify_shell()
    if not ok:
        return False, "ProgID 已删，但「打开方式」列表里的条目没清干净（可能被占用，重启后可再试）。"
    return True, "已取消关联；右键「打开方式」里不会再出现 LyLaunch。"


def _delete_tree(root, subkey: str) -> None:
    """递归删除整棵子树（winreg 没有现成的递归删除）。"""
    try:
        with winreg.OpenKey(root, subkey, 0, winreg.KEY_READ | winreg.KEY_WRITE) as k:
            children = []
            idx = 0
            while True:
                try:
                    children.append(winreg.EnumKey(k, idx))
                except OSError:
                    break
                idx += 1
    except FileNotFoundError:
        return
    for child in children:
        _delete_tree(root, subkey + "\\" + child)
    try:
        winreg.DeleteKey(root, subkey)
    except OSError:
        pass


# ---------- 系统「打开方式」 ----------
def sample_md_path() -> str:
    """给系统对话框一个真实存在的 .md，否则 OpenAs 打不开。"""
    p = Path(tempfile.gettempdir()) / "lylaunch-open-sample.md"
    if not p.exists():
        try:
            p.write_text("# 示例文档\n\n这一页只用于让 Windows 弹出「打开方式」。\n",
                         encoding="utf-8")
        except OSError:
            return ""
    return str(p)


def open_with_dialog(path: str = "") -> bool:
    """拉起 Windows 的「你要如何打开这个文件？」。用户在这里勾"始终"。"""
    target = path or sample_md_path()
    if not target or not os.path.exists(target):
        return False
    try:
        subprocess.Popen(["rundll32.exe", "shell32.dll,OpenAs_RunDLL", target],
                         close_fds=True)
        return True
    except OSError:
        return False


def open_default_apps() -> bool:
    """Win10/11 的「默认应用」设置页（用户想彻底改默认时用）。"""
    try:
        os.startfile("ms-settings:defaultapps")   # type: ignore[attr-defined]
        return True
    except OSError:
        return False
