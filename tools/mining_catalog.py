"""野矿品类、刷新点合并及独立设置；不访问游戏。"""
import json
import math
from pathlib import Path

from tools.collection_points import ROOT, _mineral_config_names, load_collection_points, load_learned_mineral_points
from tools.line_switch import DEFAULT_LINE_MAX

from common.paths import local_root

SETTINGS_PATH = local_root(ROOT) / "config" / "mining_settings.json"


def mineral_categories() -> dict[str, tuple[int, ...]]:
    groups: dict[str, set[int]] = {}
    for cid, name in _mineral_config_names().items():
        groups.setdefault(name, set()).add(cid)
    for row in load_learned_mineral_points():
        if row.get("name"):
            groups.setdefault(row["name"], set()).add(row["config_id"])
    return {name: tuple(sorted(ids)) for name, ids in sorted(groups.items())}


def merge_mineral_points(map_id: int, names: tuple[str, ...], learned: list[dict], offline: list[dict]) -> list[dict]:
    result = []
    for row in [*learned, *offline]:
        if row.get("map_id") != map_id or row.get("name") not in names or row.get("kind") != "矿点":
            continue
        try:
            point = tuple(float(v) for v in row["position"])
            cid = int(row.get("config_id") or row.get("cfg") or 0)
            if len(point) != 3 or not cid or not all(math.isfinite(v) for v in point):
                continue
        except (KeyError, TypeError, ValueError):
            continue
        if any(p["name"] == row["name"] and math.dist(p["position"], point) <= 1 for p in result):
            continue
        result.append({"name": row["name"], "config_id": cid, "position": point,
                       "key": (row["name"], *point)})
    return result


def mineral_route(map_id: int, names: tuple[str, ...]) -> list[dict]:
    try:
        offline = load_collection_points()["points"]
    except (OSError, ValueError):
        offline = []
    return merge_mineral_points(map_id, names, load_learned_mineral_points(map_id), offline)


def validate_settings(names, line_auto=False, interval_min=120.0, line_max=DEFAULT_LINE_MAX) -> dict:
    names = tuple(dict.fromkeys(str(n).strip() for n in names if str(n).strip()))
    value = float(interval_min)
    if not math.isfinite(value) or not 5 <= value <= 720:
        raise ValueError("换线间隔必须在 5 到 720 分钟之间")
    if isinstance(line_max, bool):
        raise ValueError("最大线路必须是 2 到 999 之间的整数")
    try:
        max_line = int(line_max)
    except (TypeError, ValueError) as exc:
        raise ValueError("最大线路必须是 2 到 999 之间的整数") from exc
    if not 2 <= max_line <= 999:
        raise ValueError("最大线路必须是 2 到 999 之间的整数")
    return {"names": names, "line_auto": bool(line_auto), "interval_min": value, "line_max": max_line}


def load_settings(default_interval=120.0) -> dict:
    try:
        raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not isinstance(raw.get("names", []), list):
            raise ValueError("野矿设置格式错误")
        return validate_settings(raw.get("names", []), raw.get("line_auto", False),
                                 raw.get("interval_min", default_interval),
                                 raw.get("line_max", DEFAULT_LINE_MAX))
    except (OSError, ValueError, TypeError):
        return validate_settings((), False, default_interval, DEFAULT_LINE_MAX)


def save_settings(names, line_auto, interval_min, line_max=DEFAULT_LINE_MAX) -> dict:
    settings = validate_settings(names, line_auto, interval_min, line_max)
    SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = SETTINGS_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(SETTINGS_PATH)
    return settings
