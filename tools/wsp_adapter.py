# -*- coding: utf-8 -*-
"""Compatibility adapter for the validated, useful parts of ``wsp.dll``.

The third-party DLL has no stable external ABI, so it is not loaded into the
game alongside our bridge.  This module reproduces only its observed pointer
chain syntax and JSON point catalog, and validates every resolved address
against the live process before use.
"""

from __future__ import annotations

import json
import math
import struct
from pathlib import Path
from typing import Any

from tools.mail_object_reader import _read, _read_ptr

from common.paths import local_root


ROOT = Path(__file__).resolve().parents[1]
WSP_DATA_DIR = ROOT / "data" / "wsp_points"
# 世界坐标系 -> 地图本地坐标 的每图偏移表（朋友表格/校准得到，本地=世界-偏移）。
# 游戏客户端与离线配置表都不含世界偏移（已实测内存 0 命中 + MapConfig 记录全为本地坐标），
# 该表只能由外部样本或面板“校准偏移”逐步补充。
WORLD_OFFSETS_PATH = local_root(ROOT) / "runtime" / "reports" / "world_offsets.json"
# Chain semantics verified against the live client (see _probe_playercoord.py):
#   - move_speed     3350628+B8+10+30        reads the current move speed (3.53)
#   - player_coord   3350628+B8+10+18+10+38+90  reads the rendered world position (x, height, z);
#     this is the chain WSP's teleport writer (0x155D0) writes 3 floats to.  The old
#     "player_vision" label on this exact string was a misnomer; 3350628+B8+10+20+10+70+1F8
#     is NOT the player coordinate and is dropped here.
WSP_CHAINS = {
    "move_speed": "3350628+B8+10+30",
    "player_coord": "3350628+B8+10+18+10+38+90",
    "field_view": "368C1F8+90+80+38+10+28+28",
}


def _resolve_chain(pm: Any, game_assembly_base: int, chain: str) -> tuple[int, list[int]]:
    try:
        offsets = [int(part, 16) for part in chain.split("+")]
    except ValueError as exc:
        raise ValueError(f"WSP 指针链格式错误: {chain}") from exc
    address = int(game_assembly_base) + offsets[0]
    trace = [address]
    for offset in offsets[1:]:
        pointer = _read_ptr(pm, address)
        if pointer < 0x10000:
            return 0, trace
        address = pointer + offset
        trace.append(address)
    return address, trace


def _read_float(pm: Any, address: int) -> float | None:
    raw = _read(pm, address, 4)
    if raw is None:
        return None
    value = struct.unpack("<f", raw)[0]
    return value if math.isfinite(value) else None


def probe_wsp_chains(pm: Any, game_assembly_base: int) -> dict[str, Any]:
    """Resolve all researched chains and expose only value-shape evidence."""
    result: dict[str, Any] = {}
    for name, chain in WSP_CHAINS.items():
        address, trace = _resolve_chain(pm, game_assembly_base, chain)
        value = _read_float(pm, address) if address else None
        valid = False
        if name == "move_speed":
            valid = value is not None and 0 < value <= 1_000
        elif name == "field_view":
            valid = value is not None and 1 <= value <= 360
        result[name] = {
            "chain": chain,
            "address": f"0x{address:X}" if address else "",
            "trace": [f"0x{item:X}" for item in trace],
            "value": value,
            "verified": valid,
        }
    return result


def set_wsp_move_speed(pm: Any, game_assembly_base: int, speed: float) -> dict[str, Any]:
    """Write the live WSP MoveSpeed endpoint and verify the exact read-back."""
    value = float(speed)
    if not math.isfinite(value) or not 0 < value <= 1_000:
        raise ValueError("速度必须在 0 到 1000 之间")
    if not getattr(pm, "allow_writes", False):
        raise PermissionError("当前实验会话未开启内存写入")
    probe = probe_wsp_chains(pm, game_assembly_base)["move_speed"]
    if not probe["verified"]:
        raise RuntimeError("WSP MoveSpeed 指针链未通过当前版本的实时校验")
    address = int(str(probe["address"]), 0)
    before = _read_float(pm, address)
    pm.write_float(address, value, reason="wsp-compatible MoveSpeed chain")
    after = _read_float(pm, address)
    if after is None or not math.isclose(after, value, rel_tol=0.0, abs_tol=0.0001):
        raise RuntimeError(f"MoveSpeed 写入回读失败: expected={value}, actual={after}")
    return {
        "operation": "set_wsp_move_speed",
        "chain": probe["chain"],
        "address": probe["address"],
        "before": before,
        "after": after,
    }


def reset_wsp_move_speed(pm: Any, game_assembly_base: int, default_speed: float) -> dict[str, Any]:
    """Restore the speed captured from the game at the start of this session."""
    result = set_wsp_move_speed(pm, game_assembly_base, float(default_speed))
    result["operation"] = "reset_wsp_move_speed"
    result["default"] = float(default_speed)
    return result


def _read_vec3f(pm: Any, address: int) -> tuple[float, float, float] | None:
    """Read 3 consecutive little-endian floats at the resolved chain address."""
    raw = _read(pm, address, 12)
    if raw is None:
        return None
    value = struct.unpack("<3f", raw)
    if not all(math.isfinite(item) and abs(item) <= 1_000_000 for item in value):
        return None
    return value


def set_wsp_player_coord(pm: Any, game_assembly_base: int, target: tuple[float, float, float]) -> dict[str, Any]:
    """Write 3 floats to the verified PlayerCoord chain — the rendered position.

    WSP's teleport (wsp!0x155D0) converts the JSON double x/y/z to float and
    writes each 4-byte value directly to the GameAssembly chain
    3350628+B8+10+18+10+38+90.  The live probe (_probe_playercoord.py) shows
    that exact chain currently reads the on-screen world position (x, height,
    z).  Writing here is what actually moves the rendered character; the managed
    Unit/Transform setters only change the logical field and are overwritten by
    the game's own systems every frame.
    """
    value = tuple(float(component) for component in target)
    if not all(math.isfinite(v) and abs(v) <= 100_000 for v in value):
        raise ValueError("坐标必须是有限且合理的数值")
    if not getattr(pm, "allow_writes", False):
        raise PermissionError("当前实验会话未开启内存写入")
    probe = probe_wsp_chains(pm, game_assembly_base)["player_coord"]
    if not probe["address"]:
        raise RuntimeError("PlayerCoord 链未解析成功；请确认角色已进图后重试")
    address = int(str(probe["address"]), 0)
    before = _read_vec3f(pm, address)
    if before is None:
        raise RuntimeError("PlayerCoord 链地址读取不到有效 Vector3")
    pm.write_vec3(address, value, reason="wsp-compatible PlayerCoord chain")
    after = _read_vec3f(pm, address)
    if after is None or not all(
        math.isclose(a, expected, rel_tol=0.0, abs_tol=0.0001)
        for a, expected in zip(after, value)
    ):
        raise RuntimeError(f"PlayerCoord 写入回读失败: expected={value}, actual={after}")
    return {
        "operation": "set_wsp_player_coord",
        "chain": probe["chain"],
        "address": probe["address"],
        "before": before,
        "after": after,
    }


def load_wsp_points(directory: Path | None = None) -> dict[str, list[dict[str, Any]]]:
    """Load the ``{name, coordinate:[{name,x,y,z}]}`` point schema from WSP."""
    source = Path(directory or WSP_DATA_DIR)
    result: dict[str, list[dict[str, Any]]] = {}
    if not source.is_dir():
        return result
    for path in sorted(source.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        map_name = str(data.get("name") or path.stem) if isinstance(data, dict) else path.stem
        points = data.get("coordinate") if isinstance(data, dict) else None
        if not isinstance(points, list):
            continue
        valid: list[dict[str, Any]] = []
        for point in points:
            if not isinstance(point, dict):
                continue
            try:
                xyz = tuple(float(point[key]) for key in ("x", "y", "z"))
            except (KeyError, TypeError, ValueError):
                continue
            if not all(math.isfinite(value) and abs(value) <= 1_000_000 for value in xyz):
                continue
            # WSP data stores planar x/y followed by height z.  Unity's live
            # HeroUnit Vector3 is x/height-y/planar-z, so convert explicitly.
            valid.append(
                {
                    "name": str(point.get("name") or "(未命名点)"),
                    "source_position": xyz,
                    "position": (xyz[0], xyz[2], xyz[1]),
                }
            )
        if valid:
            result[map_name] = valid
    return result


def load_all_map_points() -> list[dict[str, Any]]:
    """Load the in-game full-map NPC table exported by ``export_map_npcs.py``.

    Returns the ``points`` list (local coordinates in current exports) plus
    per-map metadata, or an empty list when the export file is missing.
    """
    report = local_root(ROOT) / "runtime" / "reports" / "all_map_npcs.json"
    if not report.is_file():
        return []
    try:
        data = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    points = data.get("points") if isinstance(data, dict) else None
    return points if isinstance(points, list) else []


def report_coordinate_frame() -> str:
    """Return the coordinate frame of the exported full-map NPC table.

    Current game versions export ``"local"`` (NpcPointConfig.Position points to
    a ``System.Single[]`` holding the same frame as the live Unit.position).
    Legacy exports produced by the old inline-float reader are ``"world"``.

    @author by zb
    """
    report = local_root(ROOT) / "runtime" / "reports" / "all_map_npcs.json"
    if not report.is_file():
        return ""
    try:
        data = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    return str(data.get("coordinate_frame") or "") if isinstance(data, dict) else ""


def points_for_map(map_id: int) -> list[dict[str, Any]]:
    """Return the exported NPC points belonging to ``map_id`` (local frame)."""
    return [point for point in load_all_map_points() if int(point.get("map_id") or 0) == int(map_id)]


def local_coordinate_for_point(point: dict[str, Any]) -> tuple[float, float, float] | None:
    """Return the teleport-ready LOCAL position of an exported config point.

    Current-version exports already store local coordinates (verified: a live
    拦路贼 monster matched its config point with distance 0.00; 清河村 points
    match the WSP local table; 清河湾 阿牛 matches the measured scene spot).

    @author by zb
    """
    position = point.get("position")
    if not isinstance(position, (list, tuple)) or len(position) != 3:
        return None
    return tuple(float(v) for v in position)


def resolve_local_offset(pm: Any, reflection_raw: Any) -> tuple[tuple[float, float, float], int | None]:
    """Legacy calibration: compute world->local offset by matching a live unit.

    Only needed for stale ``"world"`` exports produced by the old inline-float
    reader.  With a current ``"local"`` export this raises a clear error instead
    of wasting a live scan.

    @author by zb
    """
    if report_coordinate_frame() != "world":
        raise RuntimeError(
            "当前导出表是本地坐标帧（coordinate_frame=local），无需偏移校准；"
            "请直接用 local_coordinate_for_point() 的坐标瞬移"
        )
    from tools.task_live_reader import read_live_task_state

    points = load_all_map_points()
    if not points:
        raise RuntimeError("缺少全地图 NPC 数据文件；请先运行 tools/export_map_npcs.py")
    by_config: dict[int, dict[str, Any]] = {}
    for point in points:
        cid = point.get("config_id")
        if isinstance(cid, int):
            by_config.setdefault(cid, point)

    layout = reflection_raw if hasattr(reflection_raw, "scene_class") else None
    if layout is None:
        from tools.task_live_reader import layout_from_reflection

        layout = layout_from_reflection(reflection_raw)
    state = read_live_task_state(pm, layout)
    for entity in state.entities:
        import json as _json

        fields = _json.loads(str(entity["fields"]))
        cid = fields.get("config_id")
        if cid not in by_config:
            continue
        point = by_config[cid]
        world = tuple(float(v) for v in point["position"])
        local = tuple(float(v) for v in fields["position"])
        offset = tuple(round(w - l, 2) for w, l in zip(world, local))
        return offset, int(point.get("map_id") or 0)
    raise RuntimeError(
        "当前场景没有可匹配的配置点位，无法校准坐标偏移；请靠近一个已导出的 NPC 后重试"
    )


def load_world_offsets() -> dict[str, dict[str, Any]]:
    """加载世界->本地偏移表 ``runtime/reports/world_offsets.json``。

    表结构: ``{"version":1, "formula":"local = world - offset",
    "maps": {map_id: {"name":..., "offset":[x,y,z], "source":..., "anchor":{...}}}}``。
    文件缺失/损坏时返回空表而不是抛错，便于面板先展示再校准。

    @author by zb
    """
    if not WORLD_OFFSETS_PATH.is_file():
        return {}
    try:
        data = json.loads(WORLD_OFFSETS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    maps = data.get("maps") if isinstance(data, dict) else None
    return maps if isinstance(maps, dict) else {}


def map_offset(map_id: int) -> tuple[str, tuple[float, float, float]]:
    """返回 ``(地图名, 世界->本地偏移)``；未知地图抛清晰错误。"""
    key = str(int(map_id))
    maps = load_world_offsets()
    row = maps.get(key)
    if not isinstance(row, dict):
        raise KeyError(
            f"地图 {key} 还没有世界偏移数据：请用朋友表格补 runtime/reports/world_offsets.json，"
            f"或在该地图上用面板「校准偏移」就地补齐"
        )
    offset = row.get("offset")
    if not isinstance(offset, (list, tuple)) or len(offset) != 3:
        raise ValueError(f"地图 {key} 偏移表格式错误: {row!r}")
    try:
        value = tuple(float(v) for v in offset)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"地图 {key} 偏移不是数值: {offset!r}") from exc
    return str(row.get("name") or ""), value


def world_to_local(
    map_id: int,
    world: tuple[float, float, float],
) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    """把外部地图/服务器给的“世界坐标”换算成当前地图的本地坐标。

    公式（朋友表格验证，阿牛 131 锚点精确吻合）：``local = world - offset``。
    坐标顺序与游戏一致：``(x, 高度, z)``，只做逐分量减法，不做轴交换。

    Returns ``(local, offset)``。

    @author by zb
    """
    _, offset = map_offset(int(map_id))
    local = tuple(round(w - o, 2) for w, o in zip(world, offset))
    return local, offset


def local_to_world(
    map_id: int,
    local: tuple[float, float, float],
) -> tuple[tuple[float, float, float], tuple[float, float, float]]:
    """世界坐标的逆换算：``world = local + offset``。"""
    _, offset = map_offset(int(map_id))
    world = tuple(round(l + o, 2) for l, o in zip(local, offset))
    return world, offset


def save_world_offset(
    map_id: int,
    name: str,
    offset: tuple[float, float, float],
    *,
    source: str,
    anchor: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """把一组世界->本地偏移写入 ``world_offsets.json``（用于逐图校准补齐）。"""
    key = str(int(map_id))
    maps = load_world_offsets()
    maps[key] = {
        "name": str(name or ""),
        "offset": [round(float(v), 4) for v in offset],
        "source": source,
    }
    if anchor:
        maps[key]["anchor"] = anchor
    payload = {
        "version": 1,
        "formula": "local = world - offset",
        "maps": dict(sorted(maps.items(), key=lambda item: int(item[0]))),
    }
    WORLD_OFFSETS_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return payload
