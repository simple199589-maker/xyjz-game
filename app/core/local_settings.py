"""Import known settings from an old portable installation without overwriting files."""
from __future__ import annotations

import os
import shutil
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from common.paths import local_root

_REPORTS = """auto_deal_settings clawbot_binding custom_flight_points daily_task_settings
    dungeon_routes farm_maintenance farm_settings gate_positions hotkeys last_hit_profile
    learned_mineral_points learned_monster_points map_calibration model_settings
    monster_name_configs pk_settings trading_sweep_options trading_sweep_settings""".split()
_FILES = (
    Path("config/flight_bindings.json"), Path("config/mining_settings.json"),
    Path("runtime/task_schedule.json"),
    *(Path("runtime/reports") / f"{name}.json" for name in _REPORTS),
)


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
                    if _copy_missing(old, destination / relative):
                        result.copied += 1
                    else:
                        result.kept += 1
                    break
            except FileNotFoundError:
                continue
            except OSError:
                result.errors += 1
                break
    return result


def import_legacy(source: Path, destination: Path | None = None) -> ImportResult:
    """Read only named settings from a single old installation; never overwrite."""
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
