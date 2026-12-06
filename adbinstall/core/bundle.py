"""v5 S5：预设/历史导出导入（核心层，纯标准库，不 import Qt/Tk）。

换电脑时预设与历史用一个 json 文件带走（不走服务器）：
- export_bundle(path, presets=..., history_runs=..., settings=...) -> Path：
  写 {"format": "adb-installer-bundle", "version": 1,
      "presets": {...}, "history": [...], "settings": {...}}；
  presets 可传 PresetStore / dict[str, Preset] / list[Preset]，
  history_runs 为运行记录 dict 列表，settings 为 Settings/dict（只留
  安全子集）。全程不含密码（递归去掉 password/pairing_code/secret/
  token 类键，ftp_endpoints 里的 password 也去掉）。
- import_bundle(path, preset_store=None, history_store=None) -> dict：
  读回并写进给定的 store；返回 {"presets_imported", "presets_skipped",
  "history_imported", "errors"}。损坏文件（不是 json / 顶层不对 /
  format 不对 / 预设条目损坏）明确抛 ValueError，不静默吞掉；
  单条坏预设/坏历史只记进 errors，不毁整批导入。
"""
from __future__ import annotations

import json
from pathlib import Path

from ..logging_setup import get_logger
from .presets import Preset

log = get_logger(__name__)

BUNDLE_FORMAT = "adb-installer-bundle"
BUNDLE_VERSION = 1

_SECRET_HINTS = ("password", "passwd", "pairing_code", "pair_code",
                 "secret", "token", "auth")


def _scrub(obj):
    """递归去掉密码类键（不含密码出文件）。"""
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if any(h in str(k).lower() for h in _SECRET_HINTS):
                continue
            out[k] = _scrub(v)
        return out
    if isinstance(obj, list):
        return [_scrub(v) for v in obj]
    return obj


def _presets_to_dict(presets) -> dict:
    if presets is None:
        return {}
    if hasattr(presets, "to_dict"):  # 单个 Preset
        p = presets.to_dict()
        return {p.get("name", ""): p} if p.get("name") else {}
    if hasattr(presets, "_presets"):  # PresetStore
        return {name: p.to_dict() for name, p in presets._presets.items()}
    if isinstance(presets, dict):
        out = {}
        for name, p in presets.items():
            if hasattr(p, "to_dict"):
                out[str(name)] = p.to_dict()
            elif isinstance(p, dict):
                out[str(name)] = dict(p)
        return out
    if isinstance(presets, (list, tuple)):
        out = {}
        for p in presets:
            if hasattr(p, "to_dict"):
                d = p.to_dict()
                if d.get("name"):
                    out[d["name"]] = d
            elif isinstance(p, dict) and p.get("name"):
                out[p["name"]] = dict(p)
        return out
    return {}


def _settings_to_dict(settings) -> dict:
    if settings is None:
        return {}
    from dataclasses import asdict, is_dataclass
    if is_dataclass(settings):
        return _scrub(asdict(settings))
    if isinstance(settings, dict):
        return _scrub(dict(settings))
    return {}


def export_bundle(path, *, presets=None, history_runs=None,
                  settings=None) -> Path:
    """导出预设+历史+设置快照到一个 json 文件（不含密码）。返回写出的路径。"""
    payload = {
        "format": BUNDLE_FORMAT,
        "version": BUNDLE_VERSION,
        "presets": _scrub(_presets_to_dict(presets)),
        "history": _scrub([dict(r) for r in (history_runs or [])
                           if isinstance(r, dict)]),
        "settings": _settings_to_dict(settings),
    }
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    tmp.replace(path)
    return path


def preview_bundle(path) -> dict:
    """只读预览导出文件，不写任何 store。返回 {"presets": [预设名...],
    "history_runs": int, "errors": [...]}。

    v6 新 P1-2：Qt/Tk 的导入确认框在真正导入前调它，列出将被覆盖的
    同名预设。损坏文件明确抛 ValueError（文件不存在抛
    FileNotFoundError）；presets/history 字段形态不对时记进 errors，
    不毁整个预览。
    """
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"导入文件不存在：{path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"导入文件损坏：不是有效的 JSON（{exc}），"
                         "请确认文件是 ADB 批量安装工具导出的预设/历史文件") from exc
    if not isinstance(raw, dict):
        raise ValueError("导入文件损坏：顶层不是对象，请确认文件是 ADB 批量安装工具"
                         "导出的预设/历史文件")
    if raw.get("format") != BUNDLE_FORMAT:
        raise ValueError("导入文件损坏：不是 ADB 批量安装工具的预设/历史导出文件"
                         "（format 字段不对），请重新导出后再试")
    if raw.get("version") != BUNDLE_VERSION:
        raise ValueError(f"导入文件版本不受支持：{raw.get('version')}，"
                         f"本工具只认版本 {BUNDLE_VERSION}")
    presets = raw.get("presets", {})
    history = raw.get("history", [])
    errors = []
    if not isinstance(presets, dict):
        errors.append("presets 字段不是对象")
        presets = {}
    if not isinstance(history, list):
        errors.append("history 字段不是数组")
        history = []
    return {"presets": sorted(presets.keys()),
            "history_runs": len(history),
            "errors": errors}


def _history_key(rec: dict) -> tuple:
    """历史去重键：(started_at, ended_at, mode) 三元组。

    v6 G-9（新 P2-10）：同一导出文件导两次，历史不再翻倍；时间戳
    转 float 再比，int/float 混写也算同一条。Tk 迁移里已有同款去重键。
    """
    def _ts(v):
        try:
            return float(v or 0)
        except (TypeError, ValueError):
            return 0.0

    return (_ts(rec.get("started_at")), _ts(rec.get("ended_at")),
            str(rec.get("mode") or ""))


def import_bundle(path, *, preset_store=None, history_store=None) -> dict:
    """从导出文件导入预设与历史。返回计数 {"presets_imported",
    "presets_skipped", "history_imported", "history_skipped",
    "overwritten", "errors"}。

    损坏文件明确抛 ValueError（文件不存在抛 FileNotFoundError）；
    单条坏记录只进 errors，不毁整批导入。
    overwritten：被同名不同内容覆盖掉的预设名列表（供 UI 导入前确认框
    与 CLI 打印“覆盖了谁”用，v6 新 P2-11）；history_skipped：按三元组
    去重跳过的历史条数（v6 G-9）。
    """
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"导入文件不存在：{path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"导入文件损坏：不是有效的 JSON（{exc}），"
                         "请确认文件是 ADB 批量安装工具导出的预设/历史文件") from exc
    if not isinstance(raw, dict):
        raise ValueError("导入文件损坏：顶层不是对象，请确认文件是 ADB 批量安装工具"
                         "导出的预设/历史文件")
    if raw.get("format") != BUNDLE_FORMAT:
        raise ValueError("导入文件损坏：不是 ADB 批量安装工具的预设/历史导出文件"
                         "（format 字段不对），请重新导出后再试")
    if raw.get("version") != BUNDLE_VERSION:
        raise ValueError(f"导入文件版本不受支持：{raw.get('version')}，"
                         f"本工具只认版本 {BUNDLE_VERSION}")
    result = {"presets_imported": 0, "presets_skipped": 0,
              "history_imported": 0, "history_skipped": 0,
              "overwritten": [], "errors": []}

    presets = raw.get("presets", {})
    if not isinstance(presets, dict):
        raise ValueError("导入文件损坏：presets 字段不是对象")
    if preset_store is not None:
        for name, data in presets.items():
            if not isinstance(data, dict):
                result["errors"].append(f"预设 {name!r} 损坏（不是对象），已跳过")
                continue
            try:
                data = dict(data)
                data.setdefault("name", name)
                preset = Preset.from_dict(data)
                if not preset.name:
                    raise ValueError("预设没有名字")
                existing = preset_store.get(preset.name)
                # 去重：只比语义字段（名字/设备/APK/选项/模式），不比
                # created_at/updated_at——导出再导入必然刷新时间戳，
                # 全量比 to_dict() 会让去重永远命中不了。
                def _semantic(p):
                    return {"name": p.name, "mode": p.mode,
                            "devices": [dict(d.__dict__) for d in p.devices],
                            "apks": [dict(a.__dict__) for a in p.apks],
                            "options": dict(p.options or {})}
                if (existing is not None
                        and _semantic(existing) == _semantic(preset)):
                    result["presets_skipped"] += 1  # 去重：内容相同的不重复导
                    continue
                # v6 新 P2-11：同名不同内容会被覆盖——记下被覆盖的预设名，
                # 供 UI 确认框与 CLI 打印“覆盖了谁”用。
                if existing is not None:
                    result["overwritten"].append(preset.name)
                preset_store.put(preset)
                result["presets_imported"] += 1
            except Exception as exc:  # noqa: BLE001 - 单条坏预设不毁整批
                result["errors"].append(f"预设 {name!r} 损坏（{exc}），已跳过")
                log.warning("导入预设 %s 损坏，已跳过：%s", name, exc)
    elif presets:
        result["errors"].append("未传入 preset_store，预设未导入")

    history = raw.get("history", [])
    if not isinstance(history, list):
        raise ValueError("导入文件损坏：history 字段不是数组")
    if history_store is not None:
        # v6 G-9（新 P2-10）：历史导入按 (started_at, ended_at, mode)
        # 三元组去重——已有记录 + 本次文件内重复的都跳过，计入 skipped。
        try:
            seen_keys = {_history_key(r)
                         for r in history_store.list_runs()
                         if isinstance(r, dict)}
        except Exception:  # noqa: BLE001 - 读不到已有历史就不去重
            seen_keys = set()
        for rec in history:
            if not isinstance(rec, dict):
                result["errors"].append("一条历史记录损坏（不是对象），已跳过")
                continue
            try:
                # 白名单校验：至少要有 total/tasks 形态才认是运行记录。
                if "total" not in rec or "tasks" not in rec:
                    raise ValueError("缺少 total/tasks 字段")
                key = _history_key(rec)
                if key in seen_keys:
                    result["history_skipped"] += 1
                    continue
                seen_keys.add(key)
                history_store.record_run(dict(rec))
                result["history_imported"] += 1
            except Exception as exc:  # noqa: BLE001 - 单条坏历史不毁整批
                result["errors"].append(f"一条历史记录损坏（{exc}），已跳过")
                log.warning("导入历史记录损坏，已跳过：%s", exc)
    elif history:
        result["errors"].append("未传入 history_store，历史未导入")
    return result
