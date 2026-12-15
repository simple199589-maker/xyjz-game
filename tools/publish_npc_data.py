# -*- coding: utf-8 -*-
"""发布正式 NPC 静态表：runtime 导出 -> 受版本管理的 data/npc_points.json。

- 去掉运行时字段（pid / game_assembly_base / singleton_address）。
- 保留 version / source / coordinate_frame / maps 计数 / points。
- 用 app.core.npc_data 的校验器复查，输出跳过统计。

用法:
  python tools/publish_npc_data.py [SRC_JSON] [OUT_JSON]
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.paths import local_root
DEFAULT_SRC = local_root(ROOT) / "runtime" / "reports" / "all_map_npcs.json"
DEFAULT_OUT = ROOT / "data" / "npc_points.json"

NPC_DATA_VERSION = 1
_FIELDS = ("point_id", "config_id", "name", "map_id", "map_name", "position", "coordinate_frame")


def main() -> int:
    src = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_SRC
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else DEFAULT_OUT
    try:
        data = json.loads(src.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        print(f"错误：无法读取 {src}：{exc}")
        return 1
    points = data.get("points")
    if not isinstance(points, list):
        print(f"错误：{src} 缺少 points 列表")
        return 1
    cleaned: list[dict[str, object]] = []
    for point in points:
        if not isinstance(point, dict):
            continue
        cleaned.append({field: point.get(field) for field in _FIELDS})
    maps: dict[int, int] = {}
    for point in cleaned:
        try:
            map_id = int(point["map_id"] or 0)
        except (TypeError, ValueError):
            continue
        maps[map_id] = maps.get(map_id, 0) + 1
    payload = {
        "version": NPC_DATA_VERSION,
        "source": "in-game NpcPointConfigData + UnitConfig (UTF-16 direct read)",
        "coordinate_frame": "local",
        "maps": maps,
        "points": cleaned,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")

    from app.core.npc_data import load_npc_catalog

    catalog = load_npc_catalog(out)
    status = "通过" if catalog.error is None else f"异常：{catalog.error}"
    print(f"发布完成: {out}")
    print(f"总点位: {len(catalog.points)}  跳过: {catalog.skipped}  地图: {len(catalog.maps)}")
    print(f"校验: {status}")
    return 0 if catalog.error is None else 2


if __name__ == "__main__":
    raise SystemExit(main())
