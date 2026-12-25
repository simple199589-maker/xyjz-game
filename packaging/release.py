"""Build a clean Windows bundle, compile Setup, and sign GitHub metadata."""
from __future__ import annotations

import argparse
import base64
import hashlib
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from app.core.updater import (
    MANIFEST, MAX_INSTALLER, PLATFORM, Build, canonical_json, installer_name,
)

WORK = ROOT / "build" / "github-release"
DIST = ROOT / "dist" / "github-release"


def run(args: list[str | Path], **kwargs) -> None:
    subprocess.run(args, cwd=ROOT, check=True, **kwargs)


def smoke(executable: Path, state: Path, *, program: Path | None = None) -> None:
    # Neither the workspace nor a developer's LocalAppData can satisfy smoke.
    env = dict(os.environ, LOCALAPPDATA=str(state), XYJZ_CHANNEL="dev",
               XYJZ_SMOKE_PROGRAM_ROOT=str(program or executable.parent))
    try:
        run([executable, "--XYJZ-build-smoke-test"], env=env, timeout=75)
    except subprocess.SubprocessError:
        report = state / "XYJZHelper" / "logs" / "build_smoke_error.log"
        if report.is_file():
            print(report.read_text(encoding="utf-8"), file=sys.stderr)
        raise


def find_iscc(explicit: Path | None) -> Path:
    if explicit:
        return explicit.resolve(strict=True)
    located = shutil.which("ISCC.exe")
    candidates = [Path(located)] if located else []
    candidates += [Path(os.environ[var]) / "Inno Setup 6" / "ISCC.exe"
                   for var in ("ProgramFiles(x86)", "ProgramFiles") if var in os.environ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise FileNotFoundError("Inno Setup 6 not found; pass --iscc PATH")


def build(args: argparse.Namespace) -> None:
    if os.name != "nt" or struct.calcsize("P") != 8:
        raise RuntimeError("Windows and 64-bit Python are required")
    metadata = Build(args.version, args.repository, os.environ.get("XYJZ_UPDATE_PUBLIC_KEY", ""))
    iscc = find_iscc(args.iscc) if not args.bundle_only else None
    bridge_source = (ROOT / "memory" / "xyjz_bridge.py").read_text(encoding="utf-8")
    bridge = re.search(r"^BUILD_ID = (\d+)$", bridge_source, re.MULTILINE).group(1)
    run([os.environ.get("COMSPEC", "cmd.exe"), "/d", "/c", r"native\xyjz_bridge\build_x64.bat",
         "--stamped-only", "--lean-diagnostics"], timeout=240)

    WORK.mkdir(parents=True, exist_ok=True)
    DIST.mkdir(parents=True, exist_ok=True)
    # Always build into a new directory. Old dist folders can contain user data.
    with tempfile.TemporaryDirectory(dir=WORK, prefix="compile-") as temporary:
        temp = Path(temporary)
        (temp / "release.json").write_bytes(canonical_json({
            "version": metadata.version, "repository": metadata.repository,
            "public_key": metadata.public_key_b64,
        }))
        env = dict(os.environ, XYJZ_BUILD_INPUTS=str(temp), XYJZ_BRIDGE_BUILD=bridge)
        bundle = temp / "XYJZHelper"
        run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--distpath", temp,
             "--workpath", temp / "pyinstaller", ROOT / "packaging/XYJZHelper.spec"], env=env, timeout=600)
        smoke(bundle / "XYJZHelper.exe", temp / "localappdata")
        if iscc is None:
            print("Frozen bundle smoke check passed.")
            return
        run([iscc, f"/DVersion={metadata.version}", f"/DInputs={temp}",
             f"/O{DIST}", ROOT / "packaging/setup.iss"], timeout=300)
        installer = DIST / installer_name(metadata.version)
        if args.verify_install:
            verify_installer(installer, metadata.version, temp)
        print(installer)


def verify_installer(installer: Path, version: str, temp: Path) -> None:
    # Install to a disposable location, run the installed EXE, and verify a
    # settings and local model files survive a repeat install byte-for-byte.
    import winreg

    for view in (winreg.KEY_WOW64_32KEY, winreg.KEY_WOW64_64KEY):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Microsoft\Windows\CurrentVersion\Uninstall\{14C11993-B2C6-4297-86D3-D1661ED42A71}_is1",
                                0, winreg.KEY_READ | view):
                raise RuntimeError("Installer smoke requires a Windows user with no existing XYJZ Helper setup")
        except FileNotFoundError:
            pass
    install = temp / "custom install"
    state = temp / "setup-localappdata"
    settings = state / "XYJZHelper" / "runtime" / "reports" / "hotkeys.json"
    settings.parent.mkdir(parents=True)
    original = b'{"example": "Zhang San"}\n'
    settings.write_bytes(original)
    assets = {
        install / "runtime/models/Qwen3-0.6B-Instruct/Qwen3-0.6B-Q4_K_M.gguf": b"existing model fixture",
        install / "runtime/tools/llama/ggml.dll": b"existing runtime fixture",
    }
    env = dict(os.environ, LOCALAPPDATA=str(state))
    opts = [installer, f"/DIR={install}", "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-", "/XYJZSMOKEINSTALL=1"]
    try:
        run(opts, env=env, timeout=150)
        smoke(install / "versions" / version / "XYJZHelper.exe", state, program=install)
        for file, content in assets.items():
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(content)
        run(opts, env=env, timeout=150)
        smoke(install / "versions" / version / "XYJZHelper.exe", state, program=install)
        if settings.read_bytes() != original:
            raise RuntimeError("Setup overwrote client settings")
        if any(file.read_bytes() != content for file, content in assets.items()):
            raise RuntimeError("Setup overwrote model assets")
        if (state / "XYJZHelper/runtime/models").exists() or (state / "XYJZHelper/runtime/tools/llama").exists():
            raise RuntimeError("Setup or frozen startup wrote model files to LocalAppData")
    finally:
        # Avoid exposing a test install in Start or Apps & Features on the local machine.
        for uninstaller in install.glob("unins*.exe"):
            run([uninstaller, "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART"], env=env, timeout=90)
    if settings.read_bytes() != original:
        raise RuntimeError("Uninstall removed client settings")
    if any(file.read_bytes() != content for file, content in assets.items()):
        raise RuntimeError("Uninstall removed model assets")


def sign(args: argparse.Namespace) -> None:
    expected = os.environ["XYJZ_UPDATE_PUBLIC_KEY"]
    build = Build(args.version, args.repository, expected)
    key_bytes = base64.b64decode(os.environ["XYJZ_UPDATE_PRIVATE_KEY"], validate=True)
    private = Ed25519PrivateKey.from_private_bytes(key_bytes)
    if private.public_key().public_bytes_raw() != base64.b64decode(expected, validate=True):
        raise ValueError("Signing secret does not match the configured public key")
    installer = args.directory / installer_name(build.version)
    with installer.open("rb") as file:
        size = os.fstat(file.fileno()).st_size
        if not 1 <= size <= MAX_INSTALLER:
            raise ValueError("Installer size out of range")
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    payload = {"schema": 1, "repository": build.repository, "platform": PLATFORM,
               "version": build.version, "asset": installer.name, "sha256": digest, "size": size}
    signature = base64.b64encode(private.sign(canonical_json(payload))).decode("ascii")
    (args.directory / MANIFEST).write_bytes(canonical_json({"payload": payload, "signature": signature}))


def keygen(args: argparse.Namespace) -> None:
    if args.private_path.resolve().is_relative_to(ROOT):
        raise ValueError("Store the private key outside the repository")
    key = Ed25519PrivateKey.generate()
    with args.private_path.open("x", encoding="ascii") as file:
        file.write(base64.b64encode(key.private_bytes_raw()).decode("ascii"))
    print("XYJZ_UPDATE_PUBLIC_KEY=" + base64.b64encode(key.public_key().public_bytes_raw()).decode("ascii"))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    bundle = commands.add_parser("build")
    mode = bundle.add_mutually_exclusive_group()
    mode.add_argument("--bundle-only", action="store_true")
    mode.add_argument("--verify-install", action="store_true")
    bundle.add_argument("--iscc", type=Path)
    bundle.set_defaults(run=build)
    manifest = commands.add_parser("sign")
    manifest.add_argument("--directory", type=Path, required=True)
    manifest.set_defaults(run=sign)
    for command in (bundle, manifest):
        command.add_argument("--version", required=True)
        command.add_argument("--repository", required=True)
    generate = commands.add_parser("keygen")
    generate.add_argument("--private-path", type=Path, required=True)
    generate.set_defaults(run=keygen)
    args = parser.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
