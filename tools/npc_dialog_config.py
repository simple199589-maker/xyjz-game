# -*- coding: utf-8 -*-
"""离线读取任务配置：NPC -> 可接任务列表。

数据源优先用游戏的 LocalLow 配置目录；缺失时回退到仓库内的
``runtime/reports/version_*`` 配置表（只读）。仅用于面板展示和
预填任务 ID，不参与任何运行时写入。
"""
from __future__ import annotations

import glob
import os
from pathlib import Path
from typing import Any

from tools.collection_points import _decode_msg, _entries

from common.paths import local_root, resolve_report_config

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_REPORT_DIR = local_root(ROOT) / "runtime" / "reports"
_LOCALLOW_CONFIG = (
    Path(os.path.expanduser("~"))
    / "AppData"
    / "LocalLow"
    / "yxzstudio"
    / "侠义九州"
    / "Sandbox"
    / "Config"
)

_CACHE: dict[str, dict[str, Any]] = {}


def _text(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except (UnicodeDecodeError, AttributeError):
        return ""


def cached_game_config(name: str) -> Path | None:
    """Find the latest nonempty copy in the game's own LocalLow cache."""
    stem = name[:-len(".bytes")] if name.endswith(".bytes") else name
    matches = [item for item in glob.glob(str(_LOCALLOW_CONFIG / f"{stem}-*.bytes"))
               if Path(item).is_file() and Path(item).stat().st_size > 0]
    return Path(max(matches, key=lambda item: os.path.getmtime(item))) if matches else None


def _resolve_config(config_dir: Path | None, name: str) -> Path | None:
    if config_dir is not None:
        path = Path(config_dir) / name
        return path if path.is_file() else None
    cached = cached_game_config(name)
    if cached is not None:
        return cached
    try:
        return resolve_report_config(DEFAULT_REPORT_DIR, (name,)) / name
    except FileNotFoundError:
        return None


def load_npc_tasks(config_dir: Path | None = None) -> dict[str, Any]:
    """返回任务、步骤和 NPC 名称。

    - ``by_npc``：NPC 配置 ID -> 任务列表
    - ``by_id``：任务配置 ID -> 任务（含 ``objective``/``target_ids``）
    - ``handlers_by_task``：任务 ID -> 步骤列表（TaskHandlerConfigData）
    - ``npc_names``：UnitConfig 配置 ID -> 名称
    - ``unit_types``：UnitConfig 配置 ID -> 类型（2=NPC，3=怪物，6=采集物）
    """
    path = _resolve_config(config_dir, "TaskConfigData.bytes")
    if path is None:
        raise FileNotFoundError("未找到 TaskConfigData.bytes")
    key = str(path.resolve())
    cached = _CACHE.get(key)
    if cached is not None:
        return cached

    handlers: dict[int, list[dict[str, Any]]] = {}
    handler_path = _resolve_config(config_dir, "TaskHandlerConfigData.bytes")
    if handler_path is not None:
        for entry in _entries(handler_path.read_bytes()):
            step: dict[str, Any] = {"desc": "", "target_config_id": 0, "count": 0}
            task_id = 0
            for field, wire, value in _decode_msg(entry, 0, len(entry)):
                if field == 1 and wire == 0:
                    task_id = int(value)
                elif field == 3 and wire == 2:
                    step["desc"] = _text(value)
                elif field == 4 and wire == 0:
                    step["target_config_id"] = int(value)
                elif field == 5 and wire == 0:
                    step["count"] = int(value)
            if task_id:
                handlers.setdefault(task_id, []).append(step)

    npc_names: dict[int, str] = {}
    unit_types: dict[int, int] = {}
    unit_path = _resolve_config(config_dir, "UnitConfigData.bytes")
    if unit_path is not None:
        for entry in _entries(unit_path.read_bytes()):
            config_id = 0
            name = ""
            unit_type = 0
            for field, wire, value in _decode_msg(entry, 0, len(entry)):
                if field == 1 and wire == 0 and not config_id:
                    config_id = int(value)
                elif field == 2 and wire == 0 and not unit_type:
                    # 与运行时 config_type 一致：2=NPC，3=怪物，6=采集物。
                    unit_type = int(value)
                elif field == 20 and wire == 2 and not name:
                    name = _text(value)
            if config_id:
                if name:
                    npc_names[config_id] = name
                if unit_type:
                    unit_types[config_id] = unit_type

    by_id: dict[int, dict[str, Any]] = {}
    by_npc: dict[int, list[dict[str, Any]]] = {}
    for entry in _entries(path.read_bytes()):
        task: dict[str, Any] = {"task_id": 0, "name": "", "describe": "", "npc_id": 0,
                                "dialog_groups": []}
        for field, wire, value in _decode_msg(entry, 0, len(entry)):
            if field == 1 and wire == 0:
                task["task_id"] = value
            elif field == 3 and wire == 2:
                task["name"] = _text(value)
            elif field == 4 and wire == 2:
                task["describe"] = _text(value)
            elif field in (7, 10) and wire == 0 and value:
                task["npc_id"] = task["npc_id"] or value
            elif field in (11, 12) and wire == 0 and value:
                task["dialog_groups"].append(value)
        task_id = int(task["task_id"])
        if not task_id:
            continue
        steps = handlers.get(task_id, [])
        task["steps"] = steps
        task["objective"] = "；".join(step["desc"] for step in steps if step.get("desc"))
        task["target_ids"] = [int(step["target_config_id"]) for step in steps if step.get("target_config_id")]
        by_id[task_id] = task
        npc_id = int(task["npc_id"])
        if npc_id:
            by_npc.setdefault(npc_id, []).append(task)

    for tasks in by_npc.values():
        tasks.sort(key=lambda item: int(item["task_id"]))
    result = {
        "source": str(path),
        "by_id": by_id,
        "by_npc": by_npc,
        "handlers_by_task": handlers,
        "npc_names": npc_names,
        "unit_types": unit_types,
    }
    _CACHE[key] = result
    return result
