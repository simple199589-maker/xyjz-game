# -*- coding: utf-8 -*-
"""One-time offline build: parse every map collision bundle and cache raws + index.

Outputs:
  runtime/reports/collision_index.json   resource -> (bundle, raw, grid params)
  runtime/reports/collisions/collision_<resource>.raw

Run once after game updates; the dev panel only reads the cached files.
"""
from __future__ import annotations

import glob
import json
import os
import struct
import sys
from pathlib import Path

from common.paths import local_root

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parents[1]
REPORT_DIR = local_root(ROOT) / "runtime" / "reports"
COLLISION_DIR = REPORT_DIR / "collisions"
COLLISION_INDEX = REPORT_DIR / "collision_index.json"

GAME_BASE = Path(r"D:\WeGameApps\侠义九州S5电脑端\5000\侠义九州模拟器_Data\StreamingAssets\YooAssets\StandaloneWindows64")


def _parse_collision_bundle(path: Path) -> dict | None:
    import UnityPy

    env = UnityPy.load(str(path))
    for obj in env.objects:
        if int(getattr(obj, "type", -1)) == 49:
            raw = obj.get_raw_data()
            (name_len,) = struct.unpack_from("<I", raw, 0)
            name = raw[4 : 4 + name_len].decode("ascii", errors="replace")
            pos = 4 + name_len
            if pos % 4:
                pos += 4 - (pos % 4)
            pos += 4  # remaining length
            width, height = struct.unpack_from("<II", raw, pos)
            pos += 8
            cell, ox, oz = struct.unpack_from("<fff", raw, pos)
            pos += 12
            count = struct.unpack_from("<I", raw, pos)[0]
            pos += 4
            indices = struct.unpack_from(f"<{count}I", raw, pos)
            return {
                "name": name,
                "width": int(width),
                "height": int(height),
                "cell": float(cell),
                "origin_x": float(ox),
                "origin_z": float(oz),
                "count": int(count),
                "walkable_count": len(set(indices)),
                "raw": raw,
            }
    return None


def main() -> None:
    if not GAME_BASE.is_dir():
        raise FileNotFoundError(f"找不到游戏资源目录：{GAME_BASE}")
    files = sorted(glob.glob(str(GAME_BASE / "*_collision_config_*.bundle")))
    print(f"collision bundles: {len(files)}")
    COLLISION_DIR.mkdir(parents=True, exist_ok=True)
    index: dict[str, dict] = {}
    for file_path in files:
        name = os.path.basename(file_path)
        try:
            parsed = _parse_collision_bundle(Path(file_path))
        except Exception as exc:  # noqa: BLE001
            print("ERR", name, exc)
            continue
        if not parsed:
            print("NO TYPE49", name)
            continue
        raw = parsed.pop("raw")
        walkable_count = parsed.pop("walkable_count")
        resource = parsed["name"].lower().replace("_collision", "")
        raw_name = f"collision_{resource}.raw"
        (COLLISION_DIR / raw_name).write_bytes(raw)
        index[resource] = {
            "bundle": name,
            "raw": raw_name,
            "width": parsed["width"],
            "height": parsed["height"],
            "cell": parsed["cell"],
            "origin_x": parsed["origin_x"],
            "origin_z": parsed["origin_z"],
            "count": parsed["count"],
            "walkable_count": walkable_count,
            "x_min": parsed["origin_x"],
            "x_max": parsed["origin_x"] + parsed["width"] * parsed["cell"],
            "z_min": parsed["origin_z"],
            "z_max": parsed["origin_z"] + parsed["height"] * parsed["cell"],
        }
    COLLISION_INDEX.write_text(
        json.dumps({"source": str(GAME_BASE), "resources": index}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    print(f"indexed resources: {len(index)} -> {COLLISION_INDEX}")


if __name__ == "__main__":
    main()
