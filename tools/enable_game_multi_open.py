# -*- coding: utf-8 -*-
"""Enable Unity client multi-instance mode through its boot configuration.

Unity 2020.3 只要 ``boot.config`` 里存在 ``single-instance=`` 这个键，
就把客户端当单实例：**即使值为空，第二个客户端也会在初始化前直接退出**
（2026-11-13 在本机 `侠义九州长期服PC` 客户端实测：退出码 1，无 Player.log）。
本工具只删除该键，并在工作区 ``runtime/multi_open/backups`` 保留原文件备份。

用法::

    python tools\\enable_game_multi_open.py            # 只检查（dry-run）
    python tools\\enable_game_multi_open.py --apply    # 写回配置
    python tools\\enable_game_multi_open.py --restore --apply   # 还原最近备份

游戏更新或 WeGame 校验可能把 ``single-instance`` 写回去，届时重新 ``--apply``。
"""

from __future__ import annotations

import argparse
from datetime import datetime
import os
from pathlib import Path

from common.paths import local_root


ROOT = Path(__file__).resolve().parents[1]

# 当前主用客户端（2026-11-13，长期服 PC 版）在前；旧目录仅作回退。
GAME_ROOT_CANDIDATES = (
    Path(r"D:\WeGameApps\侠义九州长期服PC"),
    Path(r"D:\WeGameApps\chuzhou-pc-20261031\1002"),
    Path(r"D:\WeGameApps\侠义九州S5电脑端\5000"),
)

DATA_DIR_SUFFIX = "_Data"
DATA_DIR_PREFERENCE = ("侠义九州_Data", "侠义九州模拟器_Data")
BACKUP_DIR = local_root(ROOT) / "runtime" / "multi_open" / "backups"


def _data_dirs(game_root: Path) -> list[Path]:
    if not game_root.is_dir():
        return []
    return sorted(
        (path for path in game_root.iterdir() if path.is_dir() and path.name.endswith(DATA_DIR_SUFFIX)),
        key=lambda path: path.name,
    )


def boot_config_path(game_root: Path) -> Path:
    """Locate the Unity boot.config under a client directory.

    新客户端的数据目录叫 ``侠义九州_Data``，旧客户端是 ``侠义九州模拟器_Data``；
    这里按“已存在且带 boot.config”优先，再按约定目录名，最后回退到默认命名。
    """
    dirs = _data_dirs(game_root)
    for name in DATA_DIR_PREFERENCE:
        for directory in dirs:
            if directory.name == name and (directory / "boot.config").is_file():
                return directory / "boot.config"
    for directory in dirs:
        if (directory / "boot.config").is_file():
            return directory / "boot.config"
    for name in DATA_DIR_PREFERENCE:
        for directory in dirs:
            if directory.name == name:
                return directory / "boot.config"
    if dirs:
        return dirs[0] / "boot.config"
    return game_root / "侠义九州_Data" / "boot.config"


def resolve_game_root(explicit: Path | None = None) -> Path:
    """Return the first candidate directory that looks like a game client."""
    candidates: list[Path] = []
    if explicit is not None:
        candidates.append(explicit)
    else:
        configured = os.environ.get("XYJZ_GAME_ROOT")
        if configured:
            candidates.append(Path(configured))
        candidates.extend(GAME_ROOT_CANDIDATES)
    for candidate in candidates:
        if (candidate / "GameAssembly.dll").is_file() or boot_config_path(candidate).is_file():
            return candidate
    if explicit is not None:
        raise FileNotFoundError(f"指定目录不是可识别的游戏客户端：{explicit}")
    raise FileNotFoundError("找不到游戏客户端目录，请用 --game-root 指定；候选：" + "，".join(str(p) for p in GAME_ROOT_CANDIDATES))


def remove_single_instance_setting(content: str) -> tuple[str, int]:
    lines = content.splitlines(keepends=True)
    kept = [line for line in lines if not line.strip().lower().startswith("single-instance=")]
    return "".join(kept), len(lines) - len(kept)


def multi_open_enabled(game_root: Path) -> bool:
    """Return whether Unity's single-instance setting is absent."""
    config = boot_config_path(game_root)
    if not config.is_file():
        raise FileNotFoundError(f"Unity boot config was not found: {config}")
    return all(
        not line.strip().lower().startswith("single-instance=")
        for line in config.read_text(encoding="utf-8").splitlines()
    )


def apply_multi_open(game_root: Path, *, apply: bool) -> tuple[Path, Path | None, int]:
    config = boot_config_path(game_root)
    if not config.is_file():
        raise FileNotFoundError(f"Unity boot config was not found: {config}")

    original = config.read_text(encoding="utf-8")
    updated, removed = remove_single_instance_setting(original)
    if removed == 0:
        return config, None, 0
    if not apply:
        return config, None, removed

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    # 备份名带数据目录名，避免多客户端时自动还原拿到另一份 boot.config。
    backup = BACKUP_DIR / f"boot.config.{config.parent.name}.{timestamp}.bak"
    backup.write_text(original, encoding="utf-8", newline="")

    temporary = config.with_suffix(".config.tmp")
    temporary.write_text(updated, encoding="utf-8", newline="")
    os.replace(temporary, config)
    return config, backup, removed


def set_multi_open(game_root: Path, enabled: bool, *, apply: bool) -> tuple[Path, Path | None, int]:
    """Set the Unity client multi-open flag to the requested state.

    Enabling reuses :func:`apply_multi_open`, including its backup behavior.
    Disabling adds the ``single-instance=`` entry back to the current config;
    this preserves any settings written by a newer game update instead of
    replacing the whole file with an older backup.
    """
    if enabled:
        return apply_multi_open(game_root, apply=apply)

    config = boot_config_path(game_root)
    if not config.is_file():
        raise FileNotFoundError(f"Unity boot config was not found: {config}")

    original = config.read_text(encoding="utf-8")
    if any(line.strip().lower().startswith("single-instance=") for line in original.splitlines()):
        return config, None, 0
    if not apply:
        return config, None, 1

    suffix = "" if not original or original.endswith(("\n", "\r")) else "\n"
    updated = original + suffix + "single-instance=\n"
    temporary = config.with_suffix(".config.tmp")
    temporary.write_text(updated, encoding="utf-8", newline="")
    os.replace(temporary, config)
    return config, None, 1


def restore_boot_config(game_root: Path, backup: Path | None, *, apply: bool) -> tuple[Path, Path]:
    config = boot_config_path(game_root)
    selected = backup
    if selected is None:
        candidates = sorted(
            BACKUP_DIR.glob(f"boot.config.{config.parent.name}.*.bak"),
            key=lambda path: path.stat().st_mtime,
        )
        if not candidates:
            # 兼容旧版备份命名（不带客户端数据目录名）。
            candidates = sorted(BACKUP_DIR.glob("boot.config.*.bak"), key=lambda path: path.stat().st_mtime)
        if not candidates:
            raise FileNotFoundError(f"No multi-open backup exists in: {BACKUP_DIR}")
        selected = candidates[-1]
    if not selected.is_file():
        raise FileNotFoundError(f"Backup was not found: {selected}")
    if apply:
        temporary = config.with_suffix(".config.restore.tmp")
        temporary.write_bytes(selected.read_bytes())
        os.replace(temporary, config)
    return config, selected


def main() -> int:
    parser = argparse.ArgumentParser(description="Enable Unity client multi-open mode")
    parser.add_argument("--game-root", type=Path, help="客户端目录；缺省自动探测当前主用客户端")
    parser.add_argument("--restore", action="store_true", help="Restore boot.config from the latest backup")
    parser.add_argument("--backup", type=Path, help="Backup file to use with --restore")
    parser.add_argument("--apply", action="store_true", help="Write the change; default is dry-run")
    args = parser.parse_args()

    game_root = resolve_game_root(args.game_root)
    config = boot_config_path(game_root)
    print(f"客户端: {game_root}")
    print(f"配置:   {config}")

    if args.restore:
        restored, backup = restore_boot_config(game_root, args.backup, apply=args.apply)
        action = "已还原" if args.apply else "Dry run: would restore"
        print(f"{action}: {restored}")
        print(f"备份: {backup}")
        return 0

    if not config.is_file():
        raise FileNotFoundError(f"Unity boot config was not found: {config}")

    config, backup, removed = apply_multi_open(game_root, apply=args.apply)
    enabled = multi_open_enabled(game_root)
    if removed == 0:
        print(f"boot.config 无 single-instance 键，多开已生效：{config}")
    elif args.apply:
        print(f"已删除 {removed} 个 single-instance 设置：{config}")
        print(f"备份: {backup}")
        print(f"多开状态：{'已生效' if enabled else '未生效'}")
    else:
        print(f"Dry run: 将删除 {removed} 个 single-instance 设置：{config}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
