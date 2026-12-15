# PyInstaller spec for Windows x64. Only these checked-in data files ship.
import os
from pathlib import Path

root = Path(SPECPATH).resolve().parent
inputs = Path(os.environ["XYJZ_BUILD_INPUTS"])
bridge = os.environ["XYJZ_BRIDGE_BUILD"]
icon = root / "assets" / "xyjz_dev.ico"
a = Analysis(
    [str(root / "main.py")],
    pathex=[str(root)],
    binaries=[(str(root / "native" / "bin" / name), "native/bin") for name in (
        f"xyjz_bridge_{bridge}.dll", f"xyjz_inject_{bridge}.exe",
    )],
    datas=[(str(icon), "assets"), (str(inputs / "release.json"), ".")]
    + [(str(root / relative), str(Path(relative).parent)) for relative in (
        "data/dungeons.json", "data/npc_points.json",
        "data/wsp_points/无双城.json", "data/wsp_points/清河村.json",
    )],
    excludes=["pytest", "torch", "tensorflow", "transformers", "jax", "jaxlib",
              "keras", "flax", "diffusers", "sentence_transformers"],
    hiddenimports=[],
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="XYJZHelper", console=False,
          upx=False, icon=str(icon))
coll = COLLECT(exe, a.binaries, a.datas, upx=False, name="XYJZHelper")
