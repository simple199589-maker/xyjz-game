# -*- coding: utf-8 -*-
"""把 llama.cpp Windows AVX2 预编译包安装到项目 runtime/tools/llama。

下载 llama-*-bin-win-avx2-x64.zip 后放到 runtime/downloads/ 或项目根，
然后运行：python tools/install_llama.py
"""
from __future__ import annotations

import argparse
import shutil
import zipfile
from pathlib import Path

from common.paths import local_root

ROOT = Path(__file__).resolve().parents[1]
TARGET = local_root(ROOT) / "runtime" / "tools" / "llama"


def _find_archive(explicit: str) -> Path | None:
    if explicit:
        path = Path(explicit)
        return path if path.is_file() else None
    patterns = (
        "llama-*-bin-win-cpu-x64.zip",
        "llama-*-bin-win-avx2-x64.zip",
        "llama-*-bin-win-*.zip",
    )
    for directory in (local_root(ROOT) / "runtime" / "downloads", ROOT):
        if not directory.is_dir():
            continue
        for pattern in patterns:
            for path in directory.glob(pattern):
                if path.is_file():
                    return path
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="安装 llama.cpp 运行时到项目内")
    parser.add_argument("--zip", default="", help="llama-*-bin-win-avx2-x64.zip 路径")
    args = parser.parse_args()
    archive = _find_archive(args.zip)
    if archive is None:
        print("未找到 llama-*-bin-win-cpu-x64.zip（或 avx2 版）。")
        print(f"请放到：{local_root(ROOT) / 'runtime' / 'downloads'}")
        print("或运行：python tools/install_llama.py --zip <zip路径>")
        return 2
    TARGET.mkdir(parents=True, exist_ok=True)
    try:
        with zipfile.ZipFile(archive) as archive_file:
            archive_file.extractall(TARGET)
    except (OSError, zipfile.BadZipFile) as exc:
        print(f"解压失败：{exc}")
        return 1
    exe = next(TARGET.rglob("llama-server.exe"), None)
    if exe and exe.parent != TARGET:
        for item in list(exe.parent.iterdir()):
            destination = TARGET / item.name
            if destination.exists():
                if destination.is_dir():
                    shutil.rmtree(destination)
                else:
                    destination.unlink()
            shutil.move(str(item), str(destination))
        try:
            exe.parent.rmdir()
        except OSError:
            pass
    if not (TARGET / "llama-server.exe").is_file():
        print("安装失败：解压后没有找到 llama-server.exe")
        return 1
    print(f"安装完成：{TARGET / 'llama-server.exe'}")
    print("接下来在设置页点“补下载模型”，或先运行：")
    print(f'  python -m pip install huggingface_hub')
    print(f'  模型会下载到：{local_root(ROOT) / "runtime" / "models" / "Qwen2.5-0.5B-Instruct"}')
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
