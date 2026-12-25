# -*- coding: utf-8 -*-
"""Persist the last observed grocery NPC IDs by map and configuration."""
import json
from pathlib import Path

from common.paths import local_root

PATH = local_root(Path(__file__).resolve().parents[1]) / "runtime" / "reports" / "remote_npc_ids.json"
GROCERS = {101: 1160073, 108: 1160072}


def load_ids(path=PATH):
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        return {str(k): v for k, v in data.items() if isinstance(v, int) and not isinstance(v, bool) and 0 < v < 2**63}
    except (OSError, ValueError):
        return {}


def record_id(map_id, config_id, unit_id, path=PATH):
    if GROCERS.get(map_id) != config_id or not 0 < unit_id < 2**63:
        raise ValueError("杂货商信息无效")
    data = load_ids(path)
    data[f"{map_id}:{config_id}"] = unit_id
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def lookup_id(map_id, config_id, path=PATH):
    if GROCERS.get(map_id) != config_id:
        return None
    return load_ids(path).get(f"{map_id}:{config_id}")
