# -*- coding: utf-8 -*-
"""正式入口登录页：固定密钥校验 + 开发环境测试面板入口。"""
from __future__ import annotations

import logging
import subprocess
import sys
import json
import os
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable

from app.core.auth import FIXED_KEY, verify_key
from app.core.build_profile import is_dev_build, panel_hotkey
from app.core.logging import disk_log, disk_log_exception
from app.ui.theme import apply_theme
from tools.enable_game_multi_open import multi_open_enabled, resolve_game_root, set_multi_open

ROOT = Path(__file__).resolve().parents[2]
DEV_PANEL_PATH = ROOT / "dev_panel.py"
_CREATE_NEW_PROCESS_GROUP = 0x00000200
_SETTINGS_PATH = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "XYJZHelper" / "login.json"


def _load_game_root() -> str:
    try:
        value = json.loads(_SETTINGS_PATH.read_text(encoding="utf-8")).get("game_root", "")
        return value if isinstance(value, str) else ""
    except (OSError, ValueError, AttributeError):
        return ""


def _save_game_root(path: Path) -> None:
    _SETTINGS_PATH.parent.mkdir(parents=True, exist_ok=True)
    _SETTINGS_PATH.write_text(json.dumps({"game_root": str(path)}, ensure_ascii=False), encoding="utf-8")


class LoginWindow(tk.Toplevel):
    """启动时的模态登录窗；成功后交给 AppShell 进入托盘。"""

    def __init__(
        self,
        master: tk.Misc,
        *,
        on_success: Callable[[], None],
        on_cancel: Callable[[], None],
        dev_mode: bool | None = None,
    ) -> None:
        super().__init__(master)
        self._on_success = on_success
        self._on_cancel = on_cancel
        self._finished = False
        self._dev_mode = is_dev_build() if dev_mode is None else bool(dev_mode)
        self._dev_process: subprocess.Popen[Any] | None = None
        saved_root = _load_game_root()
        try:
            detected_root = resolve_game_root(Path(saved_root) if saved_root else None)
        except (OSError, ValueError):
            detected_root = None
        self._initial_game_root = str(detected_root) if detected_root else saved_root
        self._multi_open_state = self._read_multi_open_state(detected_root)

        self.title("侠义九州助手 · 登录")
        self.resizable(False, False)
        apply_theme(self)
        self.protocol("WM_DELETE_WINDOW", self._cancel)
        self._build_ui()
        self.bind("<Return>", lambda _event: self._submit())
        self.bind("<Escape>", lambda _event: self._cancel())
        self.after_idle(self._activate)

    # ── UI ──────────────────────────────────────────────────────────

    def _build_ui(self) -> None:
        frame = ttk.Frame(self, padding=(26, 20, 26, 18))
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)

        ttk.Label(
            frame,
            text="侠义九州助手",
            font=("Microsoft YaHei UI", 15, "bold"),
        ).grid(row=0, column=0, sticky="w")
        ttk.Label(
            frame,
            text=f"请输入密钥后登入；登入后驻留托盘，切到游戏按 {panel_hotkey()} 呼出。",
            style="Muted.TLabel",
        ).grid(row=1, column=0, sticky="w", pady=(6, 16))

        ttk.Label(frame, text="密钥").grid(row=2, column=0, sticky="w")
        self._key_var = tk.StringVar(value=FIXED_KEY if self._dev_mode else "")
        self._key_entry = ttk.Entry(
            frame,
            textvariable=self._key_var,
            width=30,
            show="*",
            style="Uniform.TEntry",
        )
        self._key_entry.grid(row=3, column=0, sticky="ew", pady=(4, 10))

        ttk.Label(frame, text="游戏目录").grid(row=4, column=0, sticky="w")
        path_frame = ttk.Frame(frame)
        path_frame.grid(row=5, column=0, sticky="ew", pady=(4, 10))
        path_frame.columnconfigure(0, weight=1)
        self._game_root_var = tk.StringVar(value=self._initial_game_root)
        ttk.Entry(path_frame, textvariable=self._game_root_var, width=42).grid(row=0, column=0, sticky="ew")
        ttk.Button(path_frame, text="浏览…", command=self._browse_game_root).grid(row=0, column=1, padx=(8, 0))

        self._multi_open_var = tk.BooleanVar(
            value=self._multi_open_state if self._multi_open_state is not None else False
        )
        ttk.Checkbutton(
            frame,
            text="开启游戏多开（允许同时运行多个游戏客户端）",
            variable=self._multi_open_var,
        ).grid(row=6, column=0, sticky="w", pady=(0, 10))

        self._login_btn = ttk.Button(
            frame,
            text="登入",
            command=self._submit,
            style="Uniform.TButton",
        )
        self._login_btn.grid(row=7, column=0, sticky="ew")

        self._status_var = tk.StringVar(value="")
        self._status_label = ttk.Label(
            frame,
            textvariable=self._status_var,
            style="Muted.TLabel",
        )
        self._status_label.grid(row=8, column=0, sticky="w", pady=(8, 0))

        if self._dev_mode and DEV_PANEL_PATH.is_file():
            ttk.Separator(frame, orient="horizontal").grid(
                row=9, column=0, sticky="ew", pady=(14, 10)
            )
            self._dev_btn = ttk.Button(
                frame,
                text="打开测试面板",
                command=self._open_dev_panel,
                style="Uniform.TButton",
            )
            self._dev_btn.grid(row=10, column=0, sticky="ew")
            ttk.Label(
                frame,
                text="开发环境入口：打开根目录 dev_panel.py（研究用面板）。",
                style="Muted.TLabel",
            ).grid(row=11, column=0, sticky="w", pady=(6, 0))
        else:
            self._dev_btn = None

    def _activate(self) -> None:
        if self._finished or not self.winfo_exists():
            return
        self._center()
        try:
            self.lift()
            self.focus_force()
            self._key_entry.focus_set()
            self.grab_set()
        except tk.TclError:
            pass

    def _center(self) -> None:
        if not self.winfo_exists():
            return
        self.update_idletasks()
        # 不强行指定高度，避免把下方“打开测试面板”裁掉；只负责居中。
        width = max(self.winfo_reqwidth(), 360)
        height = max(self.winfo_reqheight(), 220)
        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        x = max(0, (screen_w - width) // 2)
        y = max(0, (screen_h - height) // 2 - 40)
        self.geometry(f"+{x}+{y}")

    # ── 登录 ────────────────────────────────────────────────────────

    @staticmethod
    def _read_multi_open_state(game_root: Path | None) -> bool | None:
        """Read the current game setting without making login depend on it."""
        try:
            return bool(multi_open_enabled(game_root)) if game_root else None
        except Exception:
            return None

    def _browse_game_root(self) -> None:
        selected = filedialog.askdirectory(parent=self, title="选择游戏客户端目录", initialdir=self._game_root_var.get() or None)
        if not selected:
            return
        self._game_root_var.set(selected)
        try:
            root = resolve_game_root(Path(selected))
            state = self._read_multi_open_state(root)
            if state is None:
                raise FileNotFoundError("未找到游戏的 boot.config")
        except (OSError, ValueError) as exc:
            self._status_var.set(f"游戏目录无效：{exc}")
            self._status_label.config(foreground="#C42B1C")
            return
        self._multi_open_state = state
        self._multi_open_var.set(state)
        self._status_var.set("")

    def _apply_multi_open_choice(self) -> None:
        """Reconcile the login checkbox with the game's boot configuration."""
        desired = bool(self._multi_open_var.get())
        # If no client is installed yet, leaving the box unchecked should not
        # prevent the assistant from starting. Checking it still reports the
        # actionable configuration error below.
        raw_root = self._game_root_var.get().strip()
        if not raw_root and self._multi_open_state is None and not desired:
            return
        game_root = resolve_game_root(Path(raw_root) if raw_root else None)
        config, _backup, changed = set_multi_open(game_root, desired, apply=True)
        self._multi_open_state = desired
        try:
            _save_game_root(game_root)
        except OSError as exc:
            disk_log("登录", f"保存游戏目录失败：{exc}", level=logging.ERROR)
        if changed:
            disk_log("多开", f"已{'开启' if desired else '关闭'}游戏多开：{config}")

    def _submit(self) -> None:
        if self._finished:
            return
        key = self._key_var.get()
        if not str(key or "").strip():
            self._status_var.set("请输入密钥")
            self._status_label.config(foreground="#C42B1C")
            self._key_entry.focus_set()
            return
        if not verify_key(key):
            self._status_var.set("密钥错误，请重新输入")
            self._status_label.config(foreground="#C42B1C")
            try:
                self._key_entry.selection_range(0, tk.END)
                self._key_entry.focus_set()
            except tk.TclError:
                pass
            disk_log("登录", "密钥校验失败", level=logging.WARNING)
            return
        try:
            self._apply_multi_open_choice()
        except Exception as exc:
            disk_log_exception("多开", exc)
            self._status_var.set(f"多开设置失败：{exc}")
            self._status_label.config(foreground="#C42B1C")
            return
        self._status_var.set("登入成功，正在进入托盘…")
        self._status_label.config(foreground="#107C10")
        self._login_btn.config(state="disabled")
        self._key_entry.config(state="disabled")
        self.after(80, self._finish_success)

    def _finish_success(self) -> None:
        if self._finished:
            return
        self._finished = True
        self._release_grab()
        try:
            self.destroy()
        except tk.TclError:
            pass
        disk_log("登录", "密钥校验通过")
        self._on_success()

    def _cancel(self) -> None:
        if self._finished:
            return
        self._finished = True
        self._release_grab()
        try:
            self.destroy()
        except tk.TclError:
            pass
        self._on_cancel()

    def _release_grab(self) -> None:
        try:
            self.grab_release()
        except tk.TclError:
            pass

    # ── 开发环境测试面板 ────────────────────────────────────────────

    def _open_dev_panel(self) -> None:
        if self._finished:
            return
        if self._dev_process is not None and self._dev_process.poll() is None:
            self._status_var.set("测试面板已在运行")
            self._status_label.config(foreground="#555555")
            return
        if bool(getattr(sys, "frozen", False)):
            self._status_var.set("打包版不能打开源码测试面板")
            self._status_label.config(foreground="#C42B1C")
            return
        try:
            self._dev_process = subprocess.Popen(
                [sys.executable, str(DEV_PANEL_PATH)],
                cwd=str(ROOT),
                creationflags=_CREATE_NEW_PROCESS_GROUP,
            )
        except Exception as exc:
            disk_log_exception("测试面板", exc)
            self._status_var.set(f"打开测试面板失败：{exc}")
            self._status_label.config(foreground="#C42B1C")
            try:
                messagebox.showerror("打开测试面板", str(exc), parent=self)
            except tk.TclError:
                pass
            return
        disk_log("测试面板", f"已启动 PID {self._dev_process.pid}")
        self._status_var.set(f"测试面板已启动（PID {self._dev_process.pid}）")
        self._status_label.config(foreground="#555555")


__all__ = ["LoginWindow"]
