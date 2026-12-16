"""Import known settings from an old portable installation without overwriting files."""
from __future__ import annotations

import json
import os
import re
import shutil
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from common.paths import (
    COLLECTION_CATALOG_FILES, SKILL_CATALOG_FILES, TRADING_CATALOG_FILES, local_root, versioned_config_dirs,
)

_REPORTS = """auto_deal_settings clawbot_binding custom_flight_points daily_task_settings
    dungeon_routes farm_maintenance farm_settings gate_positions hotkeys last_hit_profile
    learned_mineral_points learned_monster_points map_calibration model_settings
    monster_name_configs pk_settings remote_npc_ids trading_sweep_options trading_sweep_settings
    all_map_npcs boss_by_map map_names monster_points_all_offline unit_config_names world_offsets
    """.split()
_FILES = (
    Path("config/flight_bindings.json"), Path("config/mining_settings.json"),
    Path("runtime/task_schedule.json"),
    *(Path("runtime/reports") / f"{name}.json" for name in _REPORTS),
)

_REPORT_PATH = Path("runtime/reports")
# These readers need their input tables from the same version directory.
_CONFIG_GROUPS = (
    TRADING_CATALOG_FILES, COLLECTION_CATALOG_FILES,
    ("ItemConfigData.bytes", "UnitConfigData.bytes"),
    (*SKILL_CATALOG_FILES, "BuffConfigData.bytes"), SKILL_CATALOG_FILES,
)
_CONFIG_FILES = frozenset(name for group in _CONFIG_GROUPS for name in group) | {
    "ItemSynthesisData.bytes", "ShopConfigData.bytes", "SynthesisTitleConfigData.bytes",
    "TaskConfigData.bytes", "TaskHandlerConfigData.bytes", "TransferGroupConfigData.bytes",
    "TransferPointConfigData.bytes", "VipConfigData.bytes",
}
_COLLISION_RAW = re.compile(r"collision_[A-Za-z0-9_-]+\.raw")


@dataclass
class ImportResult:
    copied: int = 0
    kept: int = 0
    errors: int = 0


def _plain(path: Path, *, directory: bool) -> bool:
    info = path.lstat()
    return (not (getattr(info, "st_file_attributes", 0) & 0x400)
            and (stat.S_ISDIR if directory else stat.S_ISREG)(info.st_mode))


def _copy_missing(source: Path, target: Path) -> bool:
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() or target.is_symlink():
        return False
    # Stage the complete file before adding the destination name. os.link never
    # replaces an existing target, including another client's concurrent write.
    fd, temp = tempfile.mkstemp(dir=target.parent, prefix=".import-")
    try:
        with os.fdopen(fd, "wb") as output, source.open("rb") as input_file:
            shutil.copyfileobj(input_file, output)
        try:
            os.link(temp, target)
            return True
        except FileExistsError:
            return False
    finally:
        Path(temp).unlink(missing_ok=True)


def _settings_root(source: Path) -> Path:
    """Accept the data folder itself as well as its runtime, reports or config folder."""
    if source.parent.name.casefold() == "reports" and source.parent.parent.name.casefold() == "runtime":
        if re.fullmatch(r"version_[0-9]{8}", source.name) or source.name.casefold() == "collisions":
            return source.parents[2]
    if source.name.casefold() == "reports" and source.parent.name.casefold() == "runtime":
        return source.parent.parent
    if source.name.casefold() in {"runtime", "config"}:
        return source.parent
    return source


def _only_portable_child(source: Path) -> Path | None:
    """Look one level inside an extracted release without guessing between installs."""
    candidates = []
    for child in source.iterdir():
        if not _plain(child, directory=True):
            continue
        if any(_plain(exe, directory=False) for exe in child.glob("XYJZHelper*.exe")):
            candidates.append(child)
            if len(candidates) > 1:
                return None
    return candidates[0] if candidates else None


def _is_plain(path: Path, *, directory: bool) -> bool:
    try:
        return _plain(path, directory=directory)
    except FileNotFoundError:
        return False


def _report_roots(source: Path) -> list[Path]:
    reports = []
    for root in (source, source / "_internal"):
        if all(_is_plain(path, directory=True) for path in (root, root / "runtime", root / _REPORT_PATH)):
            reports.append(root / _REPORT_PATH)
    return reports


def _record_copy(source: Path, target: Path, result: ImportResult) -> None:
    try:
        if _copy_missing(source, target):
            result.copied += 1
        else:
            result.kept += 1
    except OSError:
        result.errors += 1


def _import_config_tables(reports: list[Path], target: Path, result: ImportResult) -> None:
    versions = []
    for report in reports:
        for directory in versioned_config_dirs(report):
            if _is_plain(directory, directory=True):
                files = {name for name in _CONFIG_FILES if _is_plain(directory / name, directory=False)
                         and (directory / name).stat().st_size > 0}
                versions.append((directory, files))
    # Use the newest complete set for each reader, and just one source per target file.
    versions.sort(key=lambda entry: entry[0].name, reverse=True)
    selected: dict[Path, Path] = {}
    for group in (*_CONFIG_GROUPS, *((name,) for name in sorted(_CONFIG_FILES))):
        for directory, files in versions:
            if files.issuperset(group):
                for name in group:
                    selected.setdefault(Path(directory.name) / name, directory / name)
                break
    for relative, old in sorted(selected.items()):
        _record_copy(old, target / relative, result)


def _collision_resources(index: Path) -> dict:
    resources = json.loads(index.read_text(encoding="utf-8-sig"))["resources"]
    if not isinstance(resources, dict) or any(
        not isinstance(meta, dict) or not isinstance(meta.get("raw"), str)
        or not _COLLISION_RAW.fullmatch(meta["raw"]) for meta in resources.values()
    ):
        raise ValueError("Invalid collision index")
    return resources


def _import_collisions(reports: list[Path], target: Path, result: ImportResult) -> None:
    for report in reports:
        index = report / "collision_index.json"
        grids = report / "collisions"
        if not (_is_plain(index, directory=False) and _is_plain(grids, directory=True)):
            continue
        original = _collision_resources(index)
        new_index = target / index.name
        has_index = new_index.exists() or new_index.is_symlink()
        if has_index and not _is_plain(new_index, directory=False):
            return
        active = _collision_resources(new_index) if has_index else original
        # An existing index may describe a newer map. Only fill grids that match it.
        names = {meta["raw"] for resource, meta in original.items() if active.get(resource) == meta}
        for name in sorted(names):
            if _is_plain(grids / name, directory=False):
                _record_copy(grids / name, target / grids.name / name, result)
            elif not (target / grids.name / name).is_file():
                result.errors += 1
        _record_copy(index, new_index, result)
        return


def _import_from_root(source: Path, destination: Path) -> ImportResult:
    result = ImportResult()
    for relative in _FILES:
        for root in (source, source / "_internal"):
            try:
                folder = root
                if not _plain(folder, directory=True):
                    continue
                for part in relative.parts[:-1]:
                    folder /= part
                    if not _plain(folder, directory=True):
                        break
                else:
                    old = folder / relative.name
                    if not _plain(old, directory=False):
                        continue
                    _record_copy(old, destination / relative, result)
                    break
            except FileNotFoundError:
                continue
            except OSError:
                result.errors += 1
                break
    try:
        reports = _report_roots(source)
    except OSError:
        result.errors += 1
        return result
    for migrate in (_import_config_tables, _import_collisions):
        try:
            migrate(reports, destination / _REPORT_PATH, result)
        except (OSError, ValueError, KeyError, TypeError):
            result.errors += 1
    return result


def import_legacy(source: Path, destination: Path | None = None) -> ImportResult:
    """Import known settings and offline data from a single old installation; never overwrite."""
    source = source.resolve(strict=True)
    destination = (destination or local_root()).resolve()
    result = _import_from_root(source, destination)
    if result.copied or result.kept or result.errors:
        return result
    root = _settings_root(source)
    if root != source:
        return _import_from_root(root, destination)
    child = _only_portable_child(source)
    return _import_from_root(child, destination) if child is not None else result
