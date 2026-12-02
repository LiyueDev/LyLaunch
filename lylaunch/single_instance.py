"""单实例保护（对应 C# 的 Mutex + EventWaitHandle 双机制）。

① 命名 Mutex：保证全系统只有一个 LyLaunch 在跑。
② 命名内核事件 ShowSignal：第二个实例只 Set() 一下，首个实例的后台线程 WaitOne 收到后唤出窗口。
   比"广播消息"可靠（WPF/Qt 窗口常收不到广播，导致点快捷方式唤不出面板）。

③ 打开请求（2026-12 新增）：文件关联双击 `.md` 时，第二个进程要把**文件路径**交给
   已经在跑的实例，而 SetEvent 带不了字符串。做法是每个请求写一个独立的小 JSON 到
   `%LocalAppData%/LyLaunch/open_requests/`，再 SetEvent 唤醒；首个实例收事件时把目录
   清空。用"一请求一文件"而不是共用一个 jsonl，是为了彻底躲开两个进程同时读写同一
   文件时的占用/截断竞态（Windows 上 os.replace 打到被打开的文件会直接失败）。
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import threading
import time
from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR
from pathlib import Path

kernel32 = ctypes.windll.kernel32


def _instance_suffix() -> str:
    """开发态用独立的内核对象名，别和装机版抢单实例。

    源码态 `python main.py` 若沿用装机版的 Mutex，会直接判定"已有实例"：
    新进程把信号发给托盘里的旧版就退出，表现成"我刚跑起来什么都没发生"。
    打包后（`sys.frozen`）后缀为空，行为与旧版完全一致。
    """
    env = os.environ.get("LYLAUNCH_INSTANCE", "").strip()
    if env:
        return "_" + env
    return "" if getattr(sys, "frozen", False) else "_dev"


_SUFFIX = _instance_suffix()
MUTEX_NAME = "Local\\LyLaunch_SingleInstance_8c5a1f2e-2b3d-4e6f-9a1c-7d4e2f8b6c10" + _SUFFIX
SHOW_EVENT_NAME = "Local\\LyLaunch_ShowSignal_8c5a1f2e-2b3d-4e6f-9a1c-7d4e2f8b6c10" + _SUFFIX

kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, BOOL, LPCWSTR]
kernel32.CreateMutexW.restype = HANDLE
kernel32.OpenMutexW.argtypes = [DWORD, BOOL, LPCWSTR]
kernel32.OpenMutexW.restype = HANDLE
kernel32.CreateEventW.argtypes = [ctypes.c_void_p, BOOL, BOOL, LPCWSTR]
kernel32.CreateEventW.restype = HANDLE
kernel32.OpenEventW.argtypes = [DWORD, BOOL, LPCWSTR]
kernel32.OpenEventW.restype = HANDLE
kernel32.SetEvent.argtypes = [HANDLE]
kernel32.SetEvent.restype = BOOL
kernel32.WaitForSingleObject.argtypes = [HANDLE, DWORD]
kernel32.WaitForSingleObject.restype = DWORD
kernel32.CloseHandle.argtypes = [HANDLE]
kernel32.CloseHandle.restype = BOOL
kernel32.GetLastError.restype = DWORD

ERROR_ALREADY_EXISTS = 183
EVENT_MODIFY_STATE = 0x0002
INFINITE = 0xFFFFFFFF
WAIT_OBJECT_0 = 0


def is_first_instance() -> bool:
    """首个实例返回 True；已有实例在跑则返回 False。"""
    h = kernel32.CreateMutexW(None, False, MUTEX_NAME)
    return kernel32.GetLastError() != ERROR_ALREADY_EXISTS


def signal_existing_instance() -> None:
    """第二个实例调用：通知已有实例把窗口唤出来。"""
    h = kernel32.OpenEventW(EVENT_MODIFY_STATE, False, SHOW_EVENT_NAME)
    if not h:
        h = kernel32.CreateEventW(None, False, False, SHOW_EVENT_NAME)
    if h:
        kernel32.SetEvent(h)
        kernel32.CloseHandle(h)


# ---------- 打开请求（路径传递） ----------
OPEN_REQUESTS_DIRNAME = "open_requests"


def _open_requests_dir() -> Path:
    from . import paths
    # 按实例后缀分目录：开发态与装机版同时在跑时，路径不会串到对方的窗口里
    d = Path(paths.DATA_DIR) / (OPEN_REQUESTS_DIRNAME + _SUFFIX)
    d.mkdir(parents=True, exist_ok=True)
    return d


def send_open_request(path: str) -> bool:
    """请求已有实例打开 `path`，并唤醒它。成功落盘返回 True。

    写临时文件再 rename：读的一侧永远看不到半截 JSON。
    """
    if not path:
        return False
    try:
        d = _open_requests_dir()
        name = f"{time.time_ns()}-{os.getpid()}.json"
        tmp = d / (name + ".tmp")
        tmp.write_text(json.dumps({"path": path}, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, d / name)
    except Exception:
        return False
    signal_existing_instance()
    return True


def take_open_requests() -> list[str]:
    """收走当前所有待打开路径（先改名成 .taken 再读，防并发写抢）。"""
    out: list[str] = []
    try:
        d = _open_requests_dir()
    except Exception:
        return out
    try:
        files = sorted(d.glob("*.json"))
    except Exception:
        return out
    for f in files:
        taken = f.with_suffix(".taken")
        try:
            os.replace(f, taken)
        except OSError:
            continue          # 被占用/已被别人收走：留给下一次事件
        try:
            data = json.loads(taken.read_text(encoding="utf-8"))
            one = str(data.get("path") or "")
            if one:
                out.append(one)
        except Exception:
            pass
        finally:
            try:
                taken.unlink()
            except OSError:
                pass
    return out


def listen_for_show(callback) -> None:
    """首个实例调用：后台线程等待"显示信号"，收到就回调（主线程里唤出窗口）。

    回调签名是 ``callback(paths: list[str])``；`paths` 是这次一并带过来的
    待打开文件（没有就是空列表）。回调在监听线程里执行，实现方自己切成 Qt 信号。
    """
    evt = kernel32.CreateEventW(None, False, False, SHOW_EVENT_NAME)
    if not evt:
        return

    def loop() -> None:
        while True:
            try:
                ret = kernel32.WaitForSingleObject(evt, INFINITE)
                if ret == WAIT_OBJECT_0:
                    try:
                        pending = take_open_requests()
                    except Exception:
                        pending = []
                    try:
                        callback(pending)
                    except Exception:
                        # 回调里的异常不能把监听线程带走，否则之后再也唤不出窗口
                        pass
            except Exception:
                break

    t = threading.Thread(target=loop, daemon=True)
    t.start()

