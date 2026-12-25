# -*- coding: utf-8 -*-
"""Prepare recorded scene points for the game's large map."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

# Categories shared with the bridge. Keep doors and minerals first when reaching the UI limit.
MONSTER, MINERAL, GATE, GREEN_GATE, BLUE_GATE = range(5)
# Portal UnitConfig IDs, which are also present in legacy records without a destination.
_GREEN_GATE_IDS = {"731100", "731101", "731102", "731103", "731104", "731111", "731121", "731131"}
_BLUE_GATE_IDS = {"731300", "731301", "731302", "731303", "731304", "731311"}

MARK_FILTER_KINDS = {
    "all": frozenset(range(5)),
    "monster": frozenset({MONSTER}),
    "mineral": frozenset({MINERAL}),
    "gates": frozenset({GATE, GREEN_GATE, BLUE_GATE}),
    "green_gate": frozenset({GREEN_GATE}),
    "blue_gate": frozenset({BLUE_GATE}),
    "other_gate": frozenset({GATE}),
}


def normalize_map_mark_categories(categories: Iterable[str] | str | None) -> tuple[str, ...] | None:
    """Normalize public category names and reject typos before queueing work."""
    if categories is None:
        return None
    if isinstance(categories, str):
        categories = (categories,)
    selected = tuple(dict.fromkeys(str(item) for item in categories))
    if not selected or any(item not in MARK_FILTER_KINDS for item in selected):
        raise ValueError("未知的大地图标注类型")
    return selected


def map_mark_kinds(categories: Iterable[str] | str | None) -> frozenset[int] | None:
    selected = normalize_map_mark_categories(categories)
    if selected is None or "all" in selected:
        return None
    kinds: set[int] = set()
    for category in selected:
        kinds.update(MARK_FILTER_KINDS[category])
    return frozenset(kinds)


@dataclass(frozen=True)
class MapMark:
    kind: int
    x: float
    z: float


def learned_map_marks(map_id: int, categories: Iterable[str] | str | None = None) -> tuple[MapMark, ...]:
    """Use observed sources only. The renderer receives local scene X/Z."""
    from app.core.dungeon import load_gate_positions
    from tools.collection_points import load_learned_mineral_points
    from tools.monster_points import load_learned_points

    gates = load_gate_positions().get(str(map_id), {})
    return collect_map_marks(map_id, load_learned_points(), load_learned_mineral_points(map_id),
                             gates, categories=categories)


def collect_map_marks(map_id: int, monsters: Iterable[dict[str, Any]],
                      minerals: Iterable[dict[str, Any]],
                      gates: Mapping[str, Mapping[str, Iterable[object]]], *,
                      categories: Iterable[str] | str | None = None) -> tuple[MapMark, ...]:
    """Keep only this floor and merge coincident icons of the same category."""
    selected_kinds = map_mark_kinds(categories)
    marks: list[MapMark] = []
    seen: set[tuple[int, float, float]] = set()
    gate_groups = [(GREEN_GATE if config_id in _GREEN_GATE_IDS else
                    BLUE_GATE if config_id in _BLUE_GATE_IDS else GATE, positions)
                   for by_config in gates.values() for config_id, positions in by_config.items()]
    groups = (
        *gate_groups,
        (MINERAL, (r.get("position") for r in minerals if r.get("map_id") == map_id)),
        (MONSTER, (r.get("position") for r in monsters if r.get("map_id") == map_id)),
    )
    for kind, positions in groups:
        if selected_kinds is not None and kind not in selected_kinds:
            continue
        for position in positions:
            if not isinstance(position, (list, tuple)) or len(position) != 3:
                continue
            try:
                x, z = float(position[0]), float(position[2])
            except (TypeError, ValueError, OverflowError):
                continue
            if not (abs(x) <= 100_000 and abs(z) <= 100_000):
                continue
            key = (kind, round(x, 2), round(z, 2))
            if key not in seen:
                marks.append(MapMark(kind, x, z))
                seen.add(key)
    return tuple(marks)
