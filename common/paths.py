# -*- coding: utf-8 -*-
"""Project paths and runtime artifact locations."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def local_root(source_root: Path = PROJECT_ROOT) -> Path:
    """Writable client state lives outside the install directory in frozen builds."""
    if not getattr(sys, "frozen", False):
        return source_root
    return Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "XYJZHelper"


def program_root(source_root: Path = PROJECT_ROOT) -> Path:
    """Return the stable install root, or the executable directory for a portable bundle."""
    if not getattr(sys, "frozen", False):
        return source_root
    binary_dir = Path(sys.executable).resolve().parent
    # Setup installs the executable at {app}/versions/<version>/XYJZHelper.exe.
    if binary_dir.parent.name.casefold() == "versions" and re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}", binary_dir.name):
        return binary_dir.parent.parent
    return binary_dir


MODEL_DIR = program_root() / "runtime" / "models"
LLAMA_DIR = program_root() / "runtime" / "tools" / "llama"
RUNTIME_DIR = local_root() / "runtime"
REPORT_DIR = RUNTIME_DIR / "reports"
TRADING_CATALOG_FILES = ("ItemConfigData.bytes", "NumericConfigData.bytes")
COLLECTION_CATALOG_FILES = ("CollectionPointConfigData.bytes", "UnitConfigData.bytes", "MapConfigData.bytes")
SKILL_CATALOG_FILES = ("SkillConfigData.bytes", "UnitConfigData.bytes", "EffectResConfigData.bytes")
CAPTURE_DIR = RUNTIME_DIR / "captures"
NATIVE_BIN_DIR = PROJECT_ROOT / "native" / "bin"


def versioned_config_dirs(reports: Path) -> list[Path]:
    """Find dated offline configuration directories, latest first."""
    return sorted((path for path in reports.glob("version_*")
                   if re.fullmatch(r"version_[0-9]{8}", path.name) and path.is_dir()), reverse=True)


def resolve_report_config(reports: Path, required: tuple[str, ...]) -> Path:
    for directory in versioned_config_dirs(reports):
        if all((directory / name).is_file() and (directory / name).stat().st_size > 0 for name in required):
            return directory
    raise FileNotFoundError(f"未找到含 {'、'.join(required)} 的 version_* 配置目录：{reports}")


def ensure_runtime_dirs() -> None:
    for path in (RUNTIME_DIR, REPORT_DIR, CAPTURE_DIR):
        path.mkdir(parents=True, exist_ok=True)


def game_root() -> Path | None:
    """Return the configured client directory when it exists."""
    configured = os.environ.get("XYJZ_GAME_ROOT")
    candidates = [
        Path(configured) if configured else None,
        # 当前主用客户端（2026-11-13，长期服 PC 版，侠义九州.exe，x64）；
        # 旧目录保留为回退。
        Path(r"D:\WeGameApps\侠义九州长期服PC"),
        Path(r"D:\WeGameApps\chuzhou-pc-20261031\1002"),
        Path(r"D:\WeGameApps\侠义九州S5电脑端\5000"),
    ]
    for candidate in candidates:
        if candidate and (candidate / "GameAssembly.dll").is_file():
            return candidate
    return None
