# -*- coding: utf-8 -*-
"""正式桌面入口：先登录，登录成功后驻留托盘。

- 启动先显示登录页（固定密钥，见 app/core/auth.py）。
- 单实例门禁（命名互斥体）；已运行则提示后退出。
- 登录后隐藏根窗口，托盘菜单提供状态、更新与退出。
- DEL 由 HotkeySessionHost 处理：切到游戏按 DEL 注入并弹出功能面板，
  再按 DEL 隐藏/显示当前游戏实例的面板。
"""
from __future__ import annotations

import ctypes
import os
from queue import Empty, SimpleQueue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox
from pathlib import Path
from typing import Any
from urllib.error import URLError

from cryptography.exceptions import InvalidSignature

from app.core.crash_capture import install_crash_handlers  # noqa: F401  保持入口显式安装
from app.core.build_profile import is_source_runtime, panel_hotkey
from app.core.hotkey_host import HotkeySessionHost
from app.core.log_retention import schedule_maintenance
from app.core.logging import disk_log, disk_log_exception
from app.core import updater
from app.core.local_settings import import_legacy
from app.core.winutil import acquire_single_instance, release_single_instance
from app.ui.theme import apply_theme
from common.paths import LLAMA_DIR, MODEL_DIR, local_root, program_root

MUTEX_NAME = "Global\\XYJZ_Helper_DEL_20261113"
SOURCE_MUTEX_NAME = "Global\\XYJZ_Helper_Source_F12_20261207"
ROOT = Path(__file__).resolve().parents[2]
ICON_PATH = ROOT / "assets" / "xyjz_dev.ico"


def instance_mutex_name() -> str:
    return SOURCE_MUTEX_NAME if is_source_runtime() else MUTEX_NAME


def _tray_image() -> Any:
    """托盘图标：优先 assets/xyjz_dev.ico，缺失时生成蓝色占位图。"""
    try:
        from PIL import Image

        if ICON_PATH.is_file():
            return Image.open(ICON_PATH)
    except Exception:
        pass
    try:
        from PIL import Image, ImageDraw

        image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
        draw = ImageDraw.Draw(image)
        draw.rounded_rectangle((4, 4, 60, 60), radius=12, fill="#2F6FED")
        draw.text((18, 16), "X", fill="white")
        return image
    except Exception:
        return None


class AppShell(tk.Tk):
    """隐藏根窗口 + 登录页 + 托盘 + DEL 会话宿主。"""

    def __init__(self, mutex_handle: int) -> None:
        super().__init__()
        self._mutex_handle = int(mutex_handle)
        self._tray: Any = None
        self._tray_thread: threading.Thread | None = None
        self._host: HotkeySessionHost | None = None
        self._login: Any = None
        self._exiting = False
        self._updates: updater.Build | None = None
        self._update_job = False
        self._installer: tuple[Path, updater.Update] | None = None
        self._actions: SimpleQueue = SimpleQueue()
        try:
            self._updates = updater.installed_build()
        except (OSError, ValueError, KeyError) as exc:
            disk_log_exception("更新配置", exc)
        self.title("侠义九州助手")
        self.withdraw()
        apply_theme(self)

    # ── 登录 ──────────────────────────────────────────────────

    def show_login(self) -> None:
        """显示模态登录页；成功后由 LoginWindow 回调进入托盘。"""
        from app.ui.login import LoginWindow

        self._login = LoginWindow(
            self,
            on_success=self._on_login_success,
            on_cancel=self._on_login_cancel,
        )

    def _on_login_success(self) -> None:
        self._login = None
        self.start_runtime()

    def _on_login_cancel(self) -> None:
        self._login = None
        self._shutdown_without_runtime()

    def start_runtime(self) -> None:
        """登录成功后启动 DEL 钩子、会话宿主与托盘。"""
        try:
            self._host = HotkeySessionHost(
                self,
                on_exit=self._on_all_exited,
                app_icon=str(ICON_PATH) if ICON_PATH.is_file() else None,
                version_label=self._version_label(),
                on_check_updates=self._check_updates if self._updates_enabled() else None,
            )
            self._build_tray()
            self._host.start()
            self._notify_startup_once()
            disk_log("启动", f"助手已登录并进入托盘（tray={self._tray is not None}）")
            self.after(100, self._poll_host)
            self.after(5000, self._watch_tray)
        except Exception as exc:
            disk_log_exception("启动", exc)
            if self._host is not None:
                try:
                    self._host.stop()
                except Exception:
                    pass
            self._shutdown_without_runtime()
            try:
                    messagebox.showerror(
                    "启动失败",
                    f"托盘或热键初始化失败：{exc}",
                    parent=self,
                )
            except Exception:
                pass

    def _shutdown_without_runtime(self) -> None:
        """登录取消或启动失败：释放互斥体并退出。"""
        self._exiting = True
        if self._host is not None:
            try:
                self._host.stop()
            except Exception:
                pass
            self._host = None
        handle, self._mutex_handle = self._mutex_handle, 0
        release_single_instance(handle)
        try:
            self.destroy()
        except Exception:
            pass

    # ── 主线程任务泵 ──────────────────────────────────────────

    def _poll_host(self) -> None:
        host = self._host
        if host is None:
            return
        try:
            host.drain_main()
            while not self._exiting:
                try:
                    action = self._actions.get_nowait()
                except Empty:
                    break
                action()
            if not self.winfo_exists():
                return
            self.after(100, self._poll_host)
        except tk.TclError:
            # 退出销毁后仍有残留 after 回调，静默忽略
            return

    # ── 托盘 ──────────────────────────────────────────────────

    def _build_tray(self) -> None:
        import pystray

        image = _tray_image()
        if image is None:
            raise RuntimeError("托盘图标资源不可用（PIL 或 assets/xyjz_dev.ico 加载失败）")
        items = [
            pystray.MenuItem(self._version_label(), None, enabled=False),
            pystray.MenuItem("检查更新…", self._tray_check_updates, enabled=self._updates_enabled()),
        ]
        if not is_source_runtime():
            items.append(pystray.MenuItem("导入旧版配置…", self._tray_import_settings))
            items.append(pystray.MenuItem("打开数据目录", self._tray_open_settings))
            items.append(pystray.MenuItem("打开模型与运行时目录", self._tray_open_model_runtime))
        menu = pystray.Menu(
            pystray.MenuItem(lambda item: self._status_text(), None, enabled=False),
            pystray.Menu.SEPARATOR,
            *items,
            pystray.MenuItem("退出助手", self._tray_request_exit),
        )
        title = "侠义九州助手 -dev" if is_source_runtime() else "侠义九州助手"
        icon = pystray.Icon("xyjz_helper", image, title, menu)
        self._tray = icon
        self._tray_thread = threading.Thread(
            target=self._run_tray, args=(icon,), name="xyjz-tray", daemon=True
        )
        self._tray_thread.start()

    def _run_tray(self, icon: Any) -> None:
        """托盘线程入口：异常必须落盘，不能静默丢图标。"""
        try:
            icon.run()
        except Exception as exc:
            disk_log_exception("托盘", exc)

    def _watch_tray(self) -> None:
        """看护托盘线程；图标丢失时自动重建，重建失败给出退出入口。"""
        if self._exiting or self._host is None:
            return
        thread = self._tray_thread
        if thread is None or not thread.is_alive():
            disk_log("托盘", "托盘线程未运行，尝试重建托盘图标")
            self._tray = None
            self._tray_thread = None
            try:
                self._build_tray()
            except Exception as exc:
                disk_log_exception("托盘", exc)
                self._tray_unavailable(str(exc))
                return
        else:
            # Explorer 重启后图标可能丢失，visible=True 会自动重新挂载。
            tray = self._tray
            if tray is not None:
                try:
                    if not tray.visible:
                        tray.visible = True
                        disk_log("托盘", "托盘图标不可见，已尝试恢复显示")
                except Exception as exc:
                    disk_log_exception("托盘", exc)
        try:
            self.after(5000, self._watch_tray)
        except tk.TclError:
            pass

    def _tray_unavailable(self, reason: str) -> None:
        """托盘不可用时提供可见的退出方式，避免进程无声驻留、占着单实例互斥体。"""
        try:
            if messagebox.askyesno(
                "托盘不可用",
                f"托盘图标初始化失败：{reason}\n\n是否立即退出助手？",
                parent=self,
            ):
                self._on_tray_exit()
                return
        except Exception as exc:
            disk_log_exception("托盘", exc)
        try:
            self.after(30000, self._watch_tray)
        except tk.TclError:
            pass

    def _status_text(self) -> str:
        count = 0
        try:
            if self._host is not None:
                count = self._host.session_count()
        except Exception:
            pass
        if count:
            return f"状态：运行中（{count} 个会话）"
        return f"状态：运行中（等待 {panel_hotkey()}）"

    def _notify_startup_once(self) -> None:
        try:
            self._tray.notify(f"已登录。切到游戏按 {panel_hotkey()} 呼出面板。", "侠义九州助手")
        except Exception:
            pass

    def _tray_request_exit(self, icon: Any, item: Any) -> None:
        self._actions.put(self._on_tray_exit)

    def _version_label(self) -> str:
        if self._updates is not None:
            return f"当前版本：{self._updates.version}"
        return "当前版本：源码开发版" if is_source_runtime() else "当前版本：未知"

    def _updates_enabled(self) -> bool:
        return self._updates is not None and bool(self._updates.public_key_b64)

    def _tray_check_updates(self, icon: Any, item: Any) -> None:
        self._actions.put(self._check_updates)

    def _tray_import_settings(self, icon: Any, item: Any) -> None:
        self._actions.put(self._import_settings)

    def _tray_open_settings(self, icon: Any, item: Any) -> None:
        self._actions.put(self._open_settings)

    def _open_settings(self) -> None:
        try:
            data = local_root()
            data.mkdir(parents=True, exist_ok=True)
            os.startfile(data)
        except OSError as exc:
            messagebox.showerror("打开数据目录", str(exc), parent=self)

    def _tray_open_model_runtime(self, icon: Any, item: Any) -> None:
        self._actions.put(self._open_model_runtime)

    def _open_model_runtime(self) -> None:
        try:
            MODEL_DIR.mkdir(parents=True, exist_ok=True)
            LLAMA_DIR.mkdir(parents=True, exist_ok=True)
            os.startfile(program_root() / "runtime")
        except OSError as exc:
            messagebox.showerror("打开模型与运行时目录", str(exc), parent=self)

    def _import_settings(self) -> None:
        directory = filedialog.askdirectory(title="选择旧版助手或旧配置所在的文件夹", parent=self)
        if not directory:
            return
        try:
            result = import_legacy(Path(directory))
            if not (result.copied or result.kept or result.errors):
                messagebox.showwarning(
                    "导入旧版配置",
                    f"在所选位置没找到可导入的旧配置：\n{directory}\n\n"
                    "请选旧版助手 EXE 所在的文件夹，或包含旧配置的 runtime\\reports 文件夹。"
                    "如果上一级有多个旧版，请直接选要迁移的那个。",
                    parent=self,
                )
                return
            messagebox.showinfo(
                "导入旧版配置",
                f"已导入 {result.copied} 项，保留现有配置 {result.kept} 项，失败 {result.errors} 项。"
                "\n有游戏面板已打开时，请重启助手使所有设置生效。",
                parent=self,
            )
        except OSError as exc:
            messagebox.showerror("导入旧版配置", str(exc), parent=self)

    def _check_updates(self) -> None:
        build = self._updates
        if self._exiting or build is None or not build.public_key_b64:
            return
        if self._update_job:
            messagebox.showinfo("检查更新", "正在检查或下载，请稍候。", parent=self)
            return
        self._update_job = True

        def work() -> None:
            try:
                update = updater.check(build)
            except Exception as exc:
                self._actions.put(lambda error=exc: self._update_failed(error))
            else:
                self._actions.put(lambda: self._update_available(update))

        threading.Thread(target=work, daemon=True, name="release-check").start()

    def _update_failed(self, exc: Exception) -> None:
        self._update_job = False
        disk_log_exception("更新", exc)
        if isinstance(exc, (TimeoutError, URLError)):
            reason = "连接 GitHub 失败或超时，请稍后重试，也可以到 GitHub Releases 手动下载安装。"
        elif isinstance(exc, InvalidSignature):
            reason = "更新签名校验失败，无法安装。"
        else:
            reason = str(exc) or "更新失败，请稍后重试。"
        messagebox.showerror("更新失败", reason, parent=self)

    def _update_available(self, update: updater.Update | None) -> None:
        if update is None:
            self._update_job = False
            messagebox.showinfo("检查更新", "已是最新版本。", parent=self)
            return
        if not messagebox.askyesno(
            "发现新版本", f"版本 {update.version} 可用。是否现在下载并安装？"
            "\n安装包校验通过后，会先停止任务并安全退出助手，再开始安装。配置和模型会保留。",
            parent=self,
        ) or self._exiting:
            self._update_job = False
            return

        def work() -> None:
            try:
                path = updater.download(update)
            except Exception as exc:
                self._actions.put(lambda error=exc: self._update_failed(error))
            else:
                self._actions.put(lambda: self._install_update(path, update))

        threading.Thread(target=work, daemon=True, name="release-download").start()

    def _install_update(self, path: Path, update: updater.Update) -> None:
        if self._exiting:
            return
        self._installer = (path, update)
        self._on_tray_exit()

    def _on_tray_exit(self, icon: Any = None, item: Any = None) -> None:
        if self._exiting:
            return
        self._exiting = True
        host = self._host
        if host is None:
            self._shutdown_without_runtime()
            return
        host.exit_all()

    def _on_all_exited(self, failures: list[str]) -> None:
        """主线程收尾：提示失败项、停止托盘、释放互斥体并退出。"""
        self._exiting = True
        installer, self._installer = self._installer, None
        if failures:
            if installer is not None:
                title = "已取消安装更新"
                notice = "退出时未能完成以下清理，更新未启动。请重启游戏和助手后再试。\n\n"
                installer = None
            else:
                title = "退出助手"
                notice = "已退出，但以下清理未完成：\n"
            try:
                messagebox.showwarning(title, notice + "\n".join(failures), parent=self)
            except Exception:
                pass
        if self._tray is not None:
            try:
                self._tray.stop()
            except Exception:
                pass
            self._tray = None
        self._host = None
        handle, self._mutex_handle = self._mutex_handle, 0
        release_single_instance(handle)
        try:
            self.destroy()
        except Exception:
            pass
        if installer is not None:
            try:
                updater.launch(*installer)
            except (OSError, ValueError) as exc:
                disk_log_exception("启动更新安装包", exc)
                try:
                    ctypes.windll.user32.MessageBoxW(None, f"无法启动更新安装包：{exc}", "更新失败", 0x10)
                except Exception:
                    pass
        # 收尾已完成：强制结束进程，避免残留线程/托盘状态占用单实例互斥体。
        os._exit(0)


def main() -> int:
    install_crash_handlers()
    handle = acquire_single_instance(instance_mutex_name())
    if handle is None:
        try:
            ctypes.windll.user32.MessageBoxW(
                None,
                "侠义九州助手已在运行。\n"
                "如果托盘图标不可见，请在任务管理器结束对应的 python.exe 后重试。",
                "侠义九州助手",
                0x40,
            )
        except Exception:
            pass
        return 1
    try:
        app = AppShell(handle)

        def maintain_diagnostics() -> None:
            schedule_maintenance()
            app.after(120_000, maintain_diagnostics)

        maintain_diagnostics()
        app.show_login()
        app.mainloop()
        return 0
    except Exception as exc:
        disk_log_exception("启动", exc)
        release_single_instance(handle)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
