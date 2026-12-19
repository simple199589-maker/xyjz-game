# -*- coding: utf-8 -*-
"""正式桌面入口：先登录，登录成功后驻留托盘。

- 启动先显示登录页（固定密钥，见 app/core/auth.py）。
- 单实例门禁（命名互斥体）；已运行则提示后退出。
- 登录后隐藏根窗口，托盘菜单提供状态、更新与退出。
- DEL 由 HotkeySessionHost 处理：切到游戏按 DEL 注入并弹出功能面板，
  再按 DEL 隐藏/显示当前游戏实例的面板。
"""
from __future__ import annotations

import logging
import ctypes
import os
from queue import Empty, SimpleQueue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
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
from common.paths import local_root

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
        self._update_phase = "idle"
        self._update_received = 0
        self._update_total = 0
        self._update_version = ""
        self._update_dialog: tk.Toplevel | None = None
        self._update_status_label: ttk.Label | None = None
        self._update_bar: ttk.Progressbar | None = None
        self._update_detail_label: ttk.Label | None = None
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
        menu = pystray.Menu(
            pystray.MenuItem(lambda item: self._status_text(), None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("账号管理…", self._tray_accounts),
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
            disk_log("托盘", "托盘线程未运行，尝试重建托盘图标", level=logging.WARNING)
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
                        disk_log("托盘", "托盘图标不可见，已尝试恢复显示", level=logging.WARNING)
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
        if getattr(self, "_update_job", False):
            phase = getattr(self, "_update_phase", "checking")
            if phase == "downloading":
                total = getattr(self, "_update_total", 0)
                received = getattr(self, "_update_received", 0)
                percent = min(100, received * 100 // total) if total else 0
                return f"更新：已下载 {percent}%"
            return {
                "checking": "更新：正在检查新版本…",
                "installing": "更新：正在准备安装…",
            }.get(phase, "更新：正在下载…")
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

    def _tray_accounts(self, icon: Any, item: Any) -> None:
        self._actions.put(self._open_accounts)

    def _start_script_panel(
        self, pid: int, show: bool = False, range_farm: bool = False, sweep: bool = False
    ) -> None:
        host = self._host
        if host is None:
            raise RuntimeError('脚本会话宿主尚未启动')
        host.start_panel(pid, show=show, range_farm=range_farm, sweep=sweep)

    def _account_panel_status(self, pid: int) -> str:
        host = self._host
        return host.account_status(pid) if host is not None else '脚本未启动'

    def _open_accounts(self) -> None:
        from app.ui.accounts import AccountWindow

        try:
            window = getattr(self, "_accounts", None)
            if window is None or not window.winfo_exists():
                self._accounts = window = AccountWindow(
                    self, start_panel=self._start_script_panel,
                    panel_status=self._account_panel_status)
            window.deiconify()
            window.lift()
            window.focus_force()
        except (OSError, ValueError) as exc:
            messagebox.showerror("无法打开账号管理", str(exc), parent=self)

    def _tray_open_settings(self, icon: Any, item: Any) -> None:
        self._actions.put(self._open_settings)

    def _open_settings(self) -> None:
        try:
            data = local_root()
            data.mkdir(parents=True, exist_ok=True)
            os.startfile(data)
        except OSError as exc:
            messagebox.showerror("打开数据目录", str(exc), parent=self)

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
                f"已导入 {result.copied} 个文件，保留现有文件 {result.kept} 个，失败 {result.errors} 个。"
                "\n请重启助手，使已导入的设置和离线数据生效。",
                parent=self,
            )
        except OSError as exc:
            messagebox.showerror("导入旧版配置", str(exc), parent=self)

    def _render_update_dialog(self, status: str, detail: str, progress: int | None = None) -> None:
        status_label = getattr(self, "_update_status_label", None)
        bar = getattr(self, "_update_bar", None)
        detail_label = getattr(self, "_update_detail_label", None)
        if bar is not None:
            bar.stop()
            if progress is None:
                bar.configure(mode="indeterminate", maximum=100, value=0)
                bar.start(12)
            else:
                bar.configure(mode="determinate", maximum=100, value=max(0, min(100, progress)))
        if status_label is not None:
            status_label.configure(text=status)
        if detail_label is not None:
            detail_label.configure(text=detail)

    def _show_update_dialog(self, status: str, detail: str, progress: int | None = None) -> None:
        dialog = getattr(self, "_update_dialog", None)
        if dialog is None:
            if not isinstance(self, tk.Tk):
                return
            dialog = tk.Toplevel(self)
            dialog.withdraw()
            dialog.title("更新助手")
            dialog.resizable(False, False)
            frame = ttk.Frame(dialog, padding=(24, 18))
            frame.pack(fill="both", expand=True)
            ttk.Label(frame, text="更新助手", font=("Microsoft YaHei UI", 13, "bold")).pack(anchor="w")
            self._update_status_label = ttk.Label(frame)
            self._update_status_label.pack(anchor="w", pady=(12, 8))
            self._update_bar = ttk.Progressbar(frame, mode="indeterminate", maximum=100, length=430)
            self._update_bar.pack(fill="x")
            self._update_detail_label = ttk.Label(frame, style="Muted.TLabel")
            self._update_detail_label.pack(anchor="w", pady=(8, 0))
            ttk.Label(frame, style="Muted.TLabel", wraplength=410, justify="left",
                      text="关闭此窗口不会中断下载。再次从托盘或设置的「检查更新」打开此窗口。").pack(anchor="w", pady=(12, 0))
            dialog.protocol("WM_DELETE_WINDOW", dialog.withdraw)
            self._update_dialog = dialog
        AppShell._render_update_dialog(self, status, detail, progress)
        dialog.deiconify()
        dialog.lift()
        try:
            dialog.focus_force()
        except tk.TclError:
            pass

    def _close_update_dialog(self) -> None:
        dialog = getattr(self, "_update_dialog", None)
        self._update_dialog = None
        self._update_status_label = None
        self._update_bar = None
        self._update_detail_label = None
        if dialog is not None:
            try:
                dialog.destroy()
            except tk.TclError:
                pass

    def _reset_update_display(self) -> None:
        self._update_job = False
        self._update_phase = "idle"
        self._update_received = 0
        self._update_total = 0
        AppShell._close_update_dialog(self)

    def _check_updates(self) -> None:
        build = self._updates
        if self._exiting or build is None or not build.public_key_b64:
            return
        if self._update_job:
            dialog = getattr(self, "_update_dialog", None)
            if dialog is not None:
                dialog.deiconify()
                dialog.lift()
            return
        self._update_job = True
        self._update_phase = "checking"
        AppShell._show_update_dialog(self, "正在检查新版本…", "正在连接 GitHub，请稍候。")

        def work() -> None:
            try:
                update = updater.check(build)
            except Exception as exc:
                self._actions.put(lambda error=exc: self._update_failed(error))
            else:
                self._actions.put(lambda: self._update_available(update))

        threading.Thread(target=work, daemon=True, name="release-check").start()

    def _update_failed(self, exc: Exception) -> None:
        AppShell._reset_update_display(self)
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
            AppShell._reset_update_display(self)
            messagebox.showinfo("检查更新", "已是最新版本。", parent=self)
            return
        if not messagebox.askyesno(
            "发现新版本", f"版本 {update.version} 可用。是否现在下载并安装？"
            "\n安装包校验通过后，会先停止任务并安全退出助手，再开始安装。配置和模型会保留。",
            parent=self,
        ) or self._exiting:
            AppShell._reset_update_display(self)
            return
        self._update_phase = "downloading"
        self._update_received = 0
        self._update_total = update.size
        self._update_version = update.version
        AppShell._show_update_dialog(
            self,
            f"正在下载版本 {update.version}",
            f"已下载 0.00 / {update.size / (1024 * 1024):.2f} MB（0%）", progress=0,
        )

        last_reported = [-1]

        def report_progress(received: int, total: int) -> None:
            if self._exiting:
                return
            step = max(256 * 1024, total // 100)
            if received < total and last_reported[0] >= 0 and received - last_reported[0] < step:
                return
            last_reported[0] = received
            self._actions.put(lambda r=received, t=total: self._update_progress(r, t))

        def work() -> None:
            try:
                path = updater.download(update, report_progress)
            except Exception as exc:
                self._actions.put(lambda error=exc: self._update_failed(error))
            else:
                self._actions.put(lambda: self._install_update(path, update))

        threading.Thread(target=work, daemon=True, name="release-download").start()

    def _update_progress(self, received: int, total: int) -> None:
        if not getattr(self, "_update_job", False) or getattr(self, "_update_phase", "") != "downloading":
            return
        total = max(1, int(total))
        received = max(0, min(total, int(received)))
        self._update_received = received
        self._update_total = total
        percent = received * 100 // total
        if received >= total:
            status = "安装包下载完成"
            detail = "正在校验安装包…"
        else:
            status = f"正在下载版本 {getattr(self, '_update_version', '')}".rstrip()
            detail = f"已下载 {received / (1024 * 1024):.2f} / {total / (1024 * 1024):.2f} MB（{percent}%）"
        AppShell._render_update_dialog(self, status, detail, percent)

    def _install_update(self, path: Path, update: updater.Update) -> None:
        if self._exiting:
            return
        self._update_phase = "installing"
        self._update_received = update.size
        self._update_total = update.size
        AppShell._render_update_dialog(self, "安装包校验通过", "正在停止任务、退出助手并启动安装程序…", 100)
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
