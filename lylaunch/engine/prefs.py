"""每模型运行参数偏好：KV 精度 + 插件侧上下文。

只存「用户改过的那几项」，没改过的模型不写条目 —— 一律回落注册表默认值。
理由：两份数据同时说同一个模型该用多大窗口时，界面和引擎一定会对不上
（1.2.2 就踩过「滑块调到 64K、引擎还按 16K 加载」）。

文件：`%LocalAppData%\\LyLaunch\\engine\\model_prefs.json`，形如

    {"bonsai-25-27b": {"kv": "q8_0", "ctx_plugin": 65536}}

只写覆盖值，不写全集；脏值/坏文件一律当没设置过。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

VALID_KV = ("f16", "q8_0", "q4_0")


# ---------------------------------------------------------------- 文件
def prefs_path() -> Path:
    from .registry import engine_dir
    return engine_dir() / "model_prefs.json"


def _load() -> dict[str, dict]:
    try:
        raw = json.loads(prefs_path().read_text(encoding="utf-8"))
    except Exception:            # noqa: BLE001 —— 文件损坏不该让设置页打不开
        return {}
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict] = {}
    for mid, val in raw.items():
        if isinstance(mid, str) and isinstance(val, dict):
            out[mid] = val
    return out


def _save(data: dict[str, dict]) -> None:
    p = prefs_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def _entry(mid: str) -> dict:
    return dict(_load().get(mid) or {})


def _put(mid: str, key: str, value: Any) -> None:
    data = _load()
    ent = dict(data.get(mid) or {})
    if value is None:
        ent.pop(key, None)
    else:
        ent[key] = value
    if ent:
        data[mid] = ent
    else:
        data.pop(mid, None)
    _save(data)


# ---------------------------------------------------------------- 读
def kv_override(mid: str) -> str:
    """用户显式选的 KV 精度；没设置 = ""（≠「f16」，f16 是显式的）。"""
    raw = str(_entry(mid).get("kv") or "").strip().lower()
    return raw if raw in VALID_KV else ""


def kv_of(spec) -> str:
    """实际要写进 preset 的 KV 精度：用户覆盖优先，其次注册表默认。"""
    return kv_override(spec.id) or (spec.kv_cache or "")


def ctx_plugin_override(mid: str) -> int:
    """用户显式选过的插件侧上下文；没设置 = 0（≠ 出厂值）。"""
    try:
        raw = _entry(mid).get("ctx_plugin")
        return int(raw) if raw is not None else 0
    except (TypeError, ValueError):
        return 0


def ctx_plugin_of(spec) -> int:
    """插件侧上下文：用户覆盖优先，且必须被 ctx_max 截一刀。

    ``ctx_tunable=False`` 的专精模型（翻译 / OCR）直接回出厂值：它们的 UI 上没有
    可调入口，旧版本留下的覆盖也不能再影响 preset。
    """
    if not getattr(spec, "ctx_tunable", True):
        return max(2048, int(spec.ctx))
    raw = _entry(spec.id).get("ctx_plugin")
    try:
        ctx = int(raw)
    except (TypeError, ValueError):
        ctx = int(spec.ctx)
    if spec.ctx_max:
        ctx = min(ctx, int(spec.ctx_max))
    native = int(getattr(spec, "ctx_native", 0) or 0)
    if native:
        ctx = min(ctx, native)      # Router 会把超过原生窗口的值夹回去，别在界面报假的
    ctx = max(2048, ctx)
    if raw is not None and ctx != raw:
        # 文件里存着越界值（131072 > 原生 128000 这种）：读时顺手写回合法值，
        # 免得界面显示和 json 长期不一致、每次都要再截一遍
        _put(spec.id, "ctx_plugin", ctx)
    return ctx


# ---------------------------------------------------------------- 写
def set_kv(mid: str, kv: str) -> None:
    """kv 传 "" 表示恢复注册表默认。"""
    kv = str(kv or "").strip().lower()
    _put(mid, "kv", kv if kv in VALID_KV else None)


def set_ctx_plugin(mid: str, ctx: int | None) -> None:
    """ctx 传 None 表示恢复注册表默认（spec.ctx）。"""
    if ctx is None:
        _put(mid, "ctx_plugin", None)
        return
    _put(mid, "ctx_plugin", int(ctx))
