# -*- coding: utf-8 -*-
"""Launch the XYJZ business GUI shell (single instance per scope: source/dev/prod)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from common.paths import local_root, program_root

# Ultra-early crash capture: install BEFORE importing the heavy GUI stack.
# All crashes unify into logs/XYJZ_helper_error_YYYYMMDD.log
try:
    from app.core.crash_capture import install_crash_handlers

    install_crash_handlers()
except Exception:
    try:
        import traceback
        from datetime import datetime

        log_dir = local_root(ROOT) / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        day = datetime.now().strftime("%Y%m%d")
        p = log_dir / f"XYJZ_helper_error_{day}.log"
        with open(p, "a", encoding="utf-8", errors="replace") as f:
            f.write(
                f"\n[{datetime.now().isoformat(timespec='seconds')}] "
                f"BOOTSTRAP_INSTALL_FAILED\n"
            )
            f.write(traceback.format_exc())
            f.flush()
    except Exception:
        pass

BUILD_SMOKE_ARG = "--XYJZ-build-smoke-test"
from app.core.chat_listener import CHAT_LISTEN_ARG


def _run_build_smoke_test() -> int:
    """Verify that the frozen runtime and its required payload can load."""
    try:
        if not bool(getattr(sys, "frozen", False)):
            raise RuntimeError("smoke test must run from the frozen executable")

        from memory.xyjz_bridge import native_architecture

        if set(native_architecture().values()) != {0x8664}:
            raise RuntimeError("missing packaged x64 native components")
        from app.core.updater import installed_build

        if installed_build() is None:
            raise RuntimeError("missing packaged release metadata")

        from tools import llm_decision, local_llama

        expected_root = Path(os.environ.get("XYJZ_SMOKE_PROGRAM_ROOT", str(program_root()))).resolve()
        model_runtime = expected_root / "runtime"
        if (program_root() != expected_root
                or llm_decision.model_path().parents[1] != model_runtime / "models"
                or local_llama.TOOL_DIR != model_runtime / "tools" / "llama"
                or not llm_decision.SETTINGS_PATH.is_relative_to(local_root())):
            raise RuntimeError("model assets must stay under the install root; settings must stay in local data")

        # Import the real GUI stack and optional frozen dependencies without
        # creating a window or touching game processes.
        import PIL.Image  # noqa: F401
        import psutil  # noqa: F401
        import pymem  # noqa: F401
        import pystray  # noqa: F401
        import app.ui.app_shell  # noqa: F401
        import app.ui.login  # noqa: F401
        from app.core.build_profile import channel
        from app.core.dungeon import dungeon_catalog
        from app.core.npc_data import DEFAULT_NPC_DATA_PATH

        if not dungeon_catalog():
            raise RuntimeError("packaged dungeon catalog is empty")
        if not DEFAULT_NPC_DATA_PATH.is_file():
            raise FileNotFoundError(f"missing packaged NPC data: {DEFAULT_NPC_DATA_PATH}")
        # These loaders must also work when no private data has been imported.
        from tools.monster_points import load_monster_points, load_learned_points, load_config_names
        from tools.custom_flight_points import load_flight_points
        from tools.collection_points import load_learned_mineral_points
        from app.core.dungeon import load_gate_positions, load_routes

        load_monster_points()
        load_learned_points()
        load_learned_mineral_points()
        load_config_names()
        load_flight_points()
        load_gate_positions()
        load_routes()

        build_channel = channel()
        if build_channel not in {"dev", "prod"}:
            raise RuntimeError(f"unexpected build channel: {build_channel!r}")

        # 真正执行生产包的后台入口，验证无需外部 Python/源码即可启动。
        import subprocess
        from app.core.build_profile import verbose_diagnostics
        from app.core.chat_listener import listener_command

        command = listener_command()
        if verbose_diagnostics() or "--save" in command:
            raise RuntimeError("automatic diagnostics must be off in the frozen executable")
        subprocess.run(
            [*command, "--startup-check"], cwd=ROOT,
            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT,
            creationflags=0x08000000 if sys.platform == "win32" else 0,
            timeout=30, check=True,
        )
        return 0
    except Exception:
        import traceback

        traceback.print_exc()
        try:
            from datetime import datetime

            smoke_log = local_root() / "logs" / "build_smoke_error.log"
            smoke_log.parent.mkdir(parents=True, exist_ok=True)
            smoke_log.write_text(
                f"[{datetime.now().isoformat(timespec='seconds')}]\n"
                + traceback.format_exc(),
                encoding="utf-8",
            )
        except Exception:
            pass
        return 2


if __name__ == "__main__" and BUILD_SMOKE_ARG in sys.argv[1:]:
    raise SystemExit(_run_build_smoke_test())

if __name__ == "__main__" and sys.argv[1:2] == [CHAT_LISTEN_ARG]:
    from app.core.chat_listener import run_listener

    raise SystemExit(run_listener(sys.argv[2:]))

if __name__ == "__main__":
    from common.elevation import relaunch_elevated

    if not relaunch_elevated(script=Path(__file__)):
        raise SystemExit(0)


from app.ui.app_shell import main


if __name__ == "__main__":
    raise SystemExit(main())
