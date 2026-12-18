# -*- coding: utf-8 -*-
"""本地加密账号列表、自动启动登录与右键窗口管理。"""
import ctypes as ct
import ctypes.wintypes as wt
import json
import os
from pathlib import Path
from time import monotonic
from tkinter import messagebox, simpledialog, ttk
import tkinter as tk
from uuid import uuid4

import psutil

from app.core.winutil import find_window_for_pid
from app.ui import game_login
from memory.proc_inspect import PROCESS_NAMES
from tools.enable_game_multi_open import resolve_game_root

STORE = Path(os.environ.get('LOCALAPPDATA') or Path.home()) / 'XYJZHelper' / 'accounts.dpapi'
NAMES = {name.casefold() for name in PROCESS_NAMES}
WM_CLOSE = 0x0010
SW_HIDE = 0
SW_MINIMIZE = 6
SW_RESTORE = 9
CHECKED = '☑'
UNCHECKED = '☐'
DEFAULT_HINT = '批量操作：登录选择、关闭选择、全部隐藏、停止登录；右键可管理单个账号。'
BATCH_BUTTONS = (
    ('login_selected', '登录选择', 'login_selected'),
    ('close_selected', '关闭选择', 'close_selected_windows'),
    ('hide_all', '全部隐藏', 'hide_all_windows'),
    ('stop_login', '停止登录', 'stop_login'),
)


class Blob(ct.Structure):
    _fields_ = [('size', ct.c_uint32), ('data', ct.c_void_p)]


def protect(raw, decrypt=False):
    buf = ct.create_string_buffer(raw)
    source = Blob(len(raw), ct.addressof(buf))
    result = Blob()
    api = ct.windll.crypt32
    fn = api.CryptUnprotectData if decrypt else api.CryptProtectData
    if not fn(ct.byref(source), None, None, None, None, 1, ct.byref(result)):
        raise ct.WinError()
    try:
        return ct.string_at(result.data, result.size)
    finally:
        ct.windll.kernel32.LocalFree(ct.c_void_p(result.data))


def identify(proc):
    if proc.name().casefold() not in NAMES:
        raise ValueError('请选择游戏进程')
    return [proc.pid, proc.create_time(), find_window_for_pid(proc.pid)]


def _user32():
    return ct.windll.user32


def _window_owned_by(hwnd, pid):
    if not hwnd:
        return False
    u = _user32()
    u.IsWindow.argtypes = [wt.HWND]
    u.IsWindow.restype = wt.BOOL
    u.GetWindowThreadProcessId.argtypes = [wt.HWND, ct.POINTER(wt.DWORD)]
    u.GetWindowThreadProcessId.restype = wt.DWORD
    current = wt.DWORD()
    return bool(u.IsWindow(wt.HWND(hwnd))) and bool(
        u.GetWindowThreadProcessId(wt.HWND(hwnd), ct.byref(current))) and current.value == int(pid)


def checked(binding):
    """Validate a game process and its window, including a hidden window."""
    proc = psutil.Process(binding[0])
    if proc.name().casefold() not in NAMES or proc.create_time() != binding[1]:
        raise ValueError('游戏进程已变化')
    hwnd = int(binding[2] or 0)
    if _window_owned_by(hwnd, proc.pid):
        return proc
    current = identify(proc)
    if current[:2] == list(binding[:2]) and current[2]:
        binding[2] = current[2]
        return proc
    raise ValueError('游戏窗口已关闭')


def window_action(binding, action):
    """Hide, minimize, restore, or request a graceful close of a game window."""
    proc = checked(binding)
    hwnd = int(binding[2])
    u = _user32()
    u.ShowWindow.argtypes = [wt.HWND, ct.c_int]
    u.ShowWindow.restype = wt.BOOL
    u.SetForegroundWindow.argtypes = [wt.HWND]
    u.SetForegroundWindow.restype = wt.BOOL
    u.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    u.PostMessageW.restype = wt.BOOL
    if action == 'hide':
        u.ShowWindow(wt.HWND(hwnd), SW_HIDE)
    elif action == 'minimize':
        u.ShowWindow(wt.HWND(hwnd), SW_MINIMIZE)
    elif action == 'show':
        u.ShowWindow(wt.HWND(hwnd), SW_RESTORE)
        u.SetForegroundWindow(wt.HWND(hwnd))
    elif action == 'close':
        if not u.PostMessageW(wt.HWND(hwnd), WM_CLOSE, 0, 0):
            raise OSError('游戏窗口拒绝关闭消息')
    else:
        raise ValueError('未知窗口操作')
    return proc


def bridge_reports_game(pid):
    """Read an existing build's stage without injecting from the UI timer."""
    from memory import xyjz_bridge

    client = xyjz_bridge.XyjzBridge(int(pid))
    try:
        client.open()
        info = client.ping(timeout=1.0)
        if info.build_id < xyjz_bridge.UI_CONTROL_BUILD:
            return False
        return client.ui_state(timeout=1.0).get('stage') == 'game'
    except Exception:
        return False
    finally:
        try:
            client.close()
        except Exception:
            pass


def resolve_game_executable():
    """Resolve the game automatically from the app's saved choice or defaults."""
    roots = []
    try:
        from app.ui.login import _load_game_root

        saved = _load_game_root()
    except Exception:
        saved = ''
    if saved:
        try:
            roots.append(resolve_game_root(Path(saved)))
        except (OSError, ValueError):
            pass
    try:
        default = resolve_game_root()
        if default not in roots:
            roots.append(default)
    except (OSError, ValueError):
        pass
    for root in roots:
        for name in PROCESS_NAMES:
            candidate = root / name
            if candidate.is_file():
                return candidate
    raise FileNotFoundError('未自动找到游戏程序；请在助手登录页确认游戏目录')


class Editor(simpledialog.Dialog):
    def __init__(self, parent, row):
        self.row = row
        super().__init__(parent, '账号资料')

    def body(self, frame):
        self.entries = {}
        for i, (key, label) in enumerate([('user', '账号'), ('password', '密码')]):
            ttk.Label(frame, text=label).grid(row=i, column=0, padx=8)
            entry = ttk.Entry(frame, width=32, show='*' if key == 'password' else '')
            entry.insert(0, self.row.get(key, ''))
            entry.grid(row=i, column=1, pady=5)
            self.entries[key] = entry
        ttk.Label(frame, text='角色序号（1-3）').grid(row=2, column=0, padx=8)
        role_index = ttk.Spinbox(frame, from_=1, to=3, increment=1, width=8)
        role_index.insert(0, str(self.row.get('role_index', 1)))
        role_index.grid(row=2, column=1, pady=5, sticky='w')
        self.entries['role_index'] = role_index
        pw = self.entries['password']
        ttk.Checkbutton(frame, text='显示密码', command=lambda: pw.configure(
            show='' if pw.cget('show') else '*')).grid(row=3, column=1, sticky='w')
        return self.entries['user']

    def validate(self):
        if not self.entries['user'].get().strip():
            return False
        try:
            game_login.normalize_role_index(self.entries['role_index'].get())
        except ValueError as exc:
            messagebox.showwarning('账号资料', str(exc), parent=self)
            return False
        return True

    def apply(self):
        self.result = {
            'user': self.entries['user'].get().strip(),
            'password': self.entries['password'].get(),
            'role_index': game_login.normalize_role_index(self.entries['role_index'].get()),
        }


class AccountWindow(tk.Toplevel):
    def __init__(self, parent, *, start_panel=None):
        data = json.loads(protect(STORE.read_bytes(), True)) if STORE.exists() else {}
        super().__init__(parent)
        self.title('侠义九州 · 账号管理')
        self._start_panel_callback = start_panel
        self.rows = data.get('rows', {})
        for row in self.rows.values():
            row.pop('target', None)
        self.queue = []
        self.job = None
        self._steps = None
        self._logged_in = set()
        self._checked = set()

        toolbar = ttk.Frame(self)
        self._batch = {}
        for name, label, command in BATCH_BUTTONS:
            button = ttk.Button(toolbar, text=label, command=getattr(self, command))
            button.pack(side='left', padx=(0, 6))
            self._batch[name] = button

        cols = ('选择', '账号', '角色', 'PID', '状态')
        self.tree = ttk.Treeview(
            self, columns=cols, show='headings', height=14, selectmode='extended')
        for col, width in zip(cols, (84, 200, 240, 90, 120)):
            self.tree.heading(col, text=col)
            self.tree.column(col, width=width, anchor='center' if col == '选择' else 'w')
        scroll = ttk.Scrollbar(self, command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.note = ttk.Label(self, padding=10)
        self.note.pack(side='bottom', fill='x')
        toolbar.pack(side='top', fill='x', padx=12, pady=(10, 0))
        scroll.pack(side='right', fill='y')
        self.tree.pack(expand=True, fill='both', padx=(12, 0), pady=(10, 0))
        self._menu = tk.Menu(self, tearoff=False)
        self._show_panel_var = tk.BooleanVar(master=self, value=False)
        self._range_farm_var = tk.BooleanVar(master=self, value=False)
        self._sweep_var = tk.BooleanVar(master=self, value=False)
        self.tree.bind('<Button-3>', self._context_menu)
        self.tree.bind('<Button-1>', self._on_tree_click)
        self.tree.bind('<space>', self._on_check_space)
        self.tree.bind('<<TreeviewSelect>>', self._on_selection_changed)
        self.stop()
        self.refresh()
        self.tick()

    def _write_store(self):
        try:
            STORE.parent.mkdir(parents=True, exist_ok=True)
            tmp = STORE.with_suffix('.tmp')
            tmp.write_bytes(protect(json.dumps({'rows': self.rows}).encode()))
            tmp.replace(STORE)
        except OSError as exc:
            messagebox.showerror('更改未保存', str(exc), parent=self)

    def save(self):
        self._write_store()
        self.refresh()

    def tick(self):
        try:
            self.refresh()
        finally:
            # A failed process probe must not permanently stop the UI refresh
            # chain and leave rows stuck on their last displayed state.
            self.after(1500, self.tick)

    @staticmethod
    def context_actions(logged, has_row=True):
        if not has_row:
            return ('新增',)
        if logged:
            return ('隐藏', '显示', '关闭')
        return ('新增', '编辑', '删除', '登录')

    def _is_logged(self, key):
        return key in self._logged_in

    def _checked_keys(self):
        return [key for key in self.tree.get_children() if key in self._checked]

    def _on_tree_click(self, event):
        if self.tree.identify_column(event.x) != '#1':
            return None
        if self.tree.identify_region(event.x, event.y) == 'heading':
            self._toggle_all_checked()
            return 'break'
        key = self.tree.identify_row(event.y)
        if key:
            self._toggle_checked(key)
        return 'break'

    def _on_check_space(self, _event=None):
        key = self.tree.focus()
        if key and key in self.rows:
            self._toggle_checked(key)
        return 'break'

    def _toggle_checked(self, key):
        if key not in self.rows:
            return
        if key in self._checked:
            self._checked.remove(key)
        else:
            self._checked.add(key)
        values = list(self.tree.item(key).get('values') or ())
        if values:
            values[0] = CHECKED if key in self._checked else UNCHECKED
            self.tree.item(key, values=tuple(values))
        self._update_check_header()
        self._update_batch_controls()

    def _update_check_header(self):
        keys = [key for key in self.tree.get_children() if key in self.rows]
        all_checked = bool(keys) and all(key in self._checked for key in keys)
        mark = CHECKED if all_checked else UNCHECKED
        self.tree.heading('选择', text=f'选择 {mark}')

    def _toggle_all_checked(self):
        keys = [key for key in self.tree.get_children() if key in self.rows]
        if not keys:
            return
        all_checked = all(key in self._checked for key in keys)
        if all_checked:
            self._checked.difference_update(keys)
        else:
            self._checked.update(keys)
        for key in keys:
            values = list(self.tree.item(key).get('values') or ())
            if values:
                values[0] = UNCHECKED if all_checked else CHECKED
                self.tree.item(key, values=tuple(values))
        self._update_check_header()
        self._update_batch_controls()

    @staticmethod
    def _login_blocker(row, logged=False):
        if logged:
            return '已登录'
        if not str(row.get('user') or '').strip() or not str(row.get('password') or ''):
            return '缺少账号或密码'
        try:
            game_login.normalize_role_index(row.get('role_index', 1))
        except ValueError as exc:
            return str(exc)
        return ''

    def _login_ready(self, key):
        return (
            key in self.rows
            and not self._login_blocker(self.rows[key], self._is_logged(key))
        )

    def _update_batch_controls(self):
        if not hasattr(self, '_batch'):
            return
        running = bool(self.queue or self.job is not None)
        selected = self._checked_keys()
        states = {
            'login_selected': not running and any(self._login_ready(k) for k in selected),
            'close_selected': any(k in self._logged_in for k in selected),
            'hide_all': bool(self._logged_in.intersection(self.rows)),
            'stop_login': running,
        }
        for name, enabled in states.items():
            self._batch[name].state(['!disabled'] if enabled else ['disabled'])

    def _on_selection_changed(self, _event=None):
        self._update_batch_controls()

    def refresh(self):
        changed = False
        self._checked.intersection_update(self.rows)
        for key, row in self.rows.items():
            b = row.get('binding')
            pid_text = str(b[0]) if isinstance(b, list) and b else ''
            state = '未登录'
            if isinstance(b, list) and len(b) >= 3:
                try:
                    if not b[2]:
                        proc = psutil.Process(b[0])
                        if proc.name().casefold() in NAMES and proc.create_time() == b[1]:
                            current = identify(proc)
                            if current[2]:
                                row['binding'] = current
                                changed = True
                            else:
                                state = '启动中'
                        else:
                            row.pop('binding', None)
                            self._logged_in.discard(key)
                            changed = True
                    else:
                        checked(b)
                        if (key not in self._logged_in and key not in self.queue
                                and bridge_reports_game(b[0])):
                            self._logged_in.add(key)
                        state = '已登录' if self._is_logged(key) else '未登录'
                except (ValueError, OSError, psutil.Error):
                    row.pop('binding', None)
                    pid_text = ''
                    self._logged_in.discard(key)
                    changed = True
                    state = '未登录'
            else:
                self._logged_in.discard(key)
            if key in self.queue:
                state = '登录中' if key == self.queue[0] else '排队中'
            if not self.tree.exists(key):
                self.tree.insert('', 'end', iid=key)
            mark = CHECKED if key in self._checked else UNCHECKED
            self.tree.item(key, values=(
                mark, row.get('user', ''), row.get('role', ''), pid_text, state))
        if changed:
            self._write_store()
        self._update_check_header()
        self._update_batch_controls()

    def _context_menu(self, event):
        key = self.tree.identify_row(event.y) or ''
        if key:
            self.tree.selection_set(key)
            self.tree.focus(key)
        actions = self.context_actions(self._is_logged(key), bool(key))
        self._menu.delete(0, 'end')
        for label in actions:
            self._menu.add_command(
                label=label,
                command=lambda action=label, row_key=key: self._context_action(action, row_key))
        if key and key in self.rows:
            self._show_panel_var.set(bool(self.rows[key].get('show_panel')))
            self._menu.add_checkbutton(
                label='登录后弹出脚本界面',
                variable=self._show_panel_var,
                command=lambda row_key=key: self._toggle_show_panel(row_key))
            self._range_farm_var.set(bool(self.rows[key].get('range_farm')))
            self._menu.add_checkbutton(
                label='登录后开启范围挂机',
                variable=self._range_farm_var,
                command=lambda row_key=key: self._toggle_range_farm_setting(row_key))
            self._sweep_var.set(bool(self.rows[key].get('sweep')))
            self._menu.add_checkbutton(
                label='登录后开启扫货',
                variable=self._sweep_var,
                command=lambda row_key=key: self._toggle_sweep_setting(row_key))
        if actions:
            self._menu.tk_popup(event.x_root, event.y_root)
        return 'break'

    def _toggle_show_panel(self, key):
        if not key or key not in self.rows:
            return
        show = bool(self._show_panel_var.get())
        self.rows[key]['show_panel'] = show
        self._write_store()
        user = self.rows[key].get('user', '')
        self.note.configure(text=f"{user} 登录后{'弹出' if show else '不弹出'}脚本界面")

    def _toggle_range_farm_setting(self, key):
        if not key or key not in self.rows:
            return
        enabled = bool(self._range_farm_var.get())
        self.rows[key]['range_farm'] = enabled
        self._write_store()
        user = self.rows[key].get('user', '')
        self.note.configure(text=f"{user} 登录后{'开启' if enabled else '不开启'}范围挂机")

    def _toggle_sweep_setting(self, key):
        if not key or key not in self.rows:
            return
        enabled = bool(self._sweep_var.get())
        self.rows[key]['sweep'] = enabled
        self._write_store()
        user = self.rows[key].get('user', '')
        self.note.configure(text=f"{user} 登录后{'开启' if enabled else '不开启'}扫货")

    def _context_action(self, action, key):
        if action == '新增':
            self.add()
        elif action == '编辑':
            self.edit(key)
        elif action == '删除':
            self.remove(key)
        elif action == '登录':
            self.login_account(key)
        elif action in ('隐藏', '显示', '关闭'):
            self.manage_window(key, {'隐藏': 'hide', '显示': 'show', '关闭': 'close'}[action])

    def add(self):
        if self.queue:
            self.stop()
        row = Editor(self, {}).result
        if row:
            self.rows[uuid4().hex] = row
            self.save()
            self.note.configure(text=f"已新增账号 {row['user']}")

    def edit(self, key):
        if not key or key not in self.rows:
            return
        if self._is_logged(key):
            messagebox.showinfo('账号管理', '已登录账号只能隐藏、显示或关闭', parent=self)
            return
        if self.queue:
            self.stop()
        row = Editor(self, self.rows[key]).result
        if row:
            try:
                old_index = game_login.normalize_role_index(self.rows[key].get('role_index', 1))
            except ValueError:
                old_index = None
            if old_index != row['role_index']:
                self.rows[key].pop('role', None)
            self.rows[key].update(row)
            self.save()

    def remove(self, key):
        if not key or key not in self.rows:
            return
        if self._is_logged(key):
            messagebox.showinfo('账号管理', '已登录账号只能隐藏、显示或关闭', parent=self)
            return
        if self.queue:
            self.stop()
        if messagebox.askyesno('删除资料', f"删除账号 {self.rows[key].get('user', '')}？游戏不会关闭。", parent=self):
            self.rows.pop(key, None)
            self._logged_in.discard(key)
            self._checked.discard(key)
            self.tree.delete(key)
            self.save()

    def stop(self, note=None):
        if self.job is not None:
            try:
                self.after_cancel(self.job)
            except tk.TclError:
                pass
            self.job = None
        self.queue.clear()
        steps, self._steps = self._steps, None
        if steps is not None:
            try:
                steps.close()
            except Exception:
                # Closing the bridge is best effort; stale task state must
                # never keep the account window stuck in 登录中.
                pass
        self.note.configure(text=note or DEFAULT_HINT)
        self._update_batch_controls()

    def _start_login_keys(self, keys, source):
        if self.queue or self.job is not None:
            messagebox.showinfo('账号管理', '请等待当前登录任务结束，或先停止登录', parent=self)
            return False
        candidates = []
        skipped = []
        for key in keys:
            if key not in self.rows or key in candidates:
                continue
            blocker = self._login_blocker(self.rows[key], self._is_logged(key))
            if blocker:
                skipped.append(blocker)
            else:
                candidates.append(key)
        if not candidates:
            reason = '、'.join(sorted(set(skipped))) or '没有选中账号'
            self.note.configure(text=f'无法{source}：{reason}')
            return False
        self.queue = candidates
        first = self.rows[candidates[0]]
        note = f"{source}：{len(candidates)} 个账号，当前 {first.get('user', '')}"
        if skipped:
            counts = {reason: skipped.count(reason) for reason in sorted(set(skipped))}
            detail = '、'.join(f'{reason} {count}' for reason, count in counts.items())
            note += f'；已跳过 {len(skipped)} 个（{detail}）'
        self.note.configure(text=note)
        self.tree.see(candidates[0])
        self._update_batch_controls()
        self.launch()
        return True

    def login_selected(self):
        return self._start_login_keys(self._checked_keys(), '登录选择')

    def stop_login(self):
        self.stop('登录已停止')
        self.refresh()

    def login_account(self, key):
        if not key or key not in self.rows:
            return
        if self.queue or self.job is not None:
            messagebox.showinfo('账号管理', '请等待当前登录任务结束，或先停止登录', parent=self)
            return
        blocker = self._login_blocker(self.rows[key], self._is_logged(key))
        if blocker:
            messagebox.showinfo('登录', f"{self.rows[key].get('user', '')} 无法登录：{blocker}", parent=self)
            return
        self.tree.selection_set(key)
        self.tree.see(key)
        self._start_login_keys([key], '登录账号')

    def run_steps(self, steps):
        # An already queued Tk callback can arrive just after a stop/restart.
        # Only the generator owned by the current queue may advance state.
        if self._steps is not steps:
            return
        key = self.queue[0] if self.queue else ''
        self.job = None
        try:
            delay, status = next(steps)
        except StopIteration:
            if self._steps is steps:
                self._steps = None
            if key:
                self.queue.pop(0)
                self._logged_in.add(key)
            if self.queue:
                if key:
                    self._after_login(key)
                self.launch()
            else:
                self.stop()
                if key:
                    issues = self._after_login(key)
                    note = f"{self.rows[key].get('user', '')} 已登录"
                    if issues:
                        note += '；' + '；'.join(issues)
                    self.note.configure(text=note)
                    self.refresh()
                else:
                    self._update_batch_controls()
            return
        except (OSError, ValueError, RuntimeError, TimeoutError, psutil.Error) as exc:
            if self._steps is steps:
                self._steps = None
            if key:
                self._logged_in.discard(key)
            reason = '游戏进程已变化' if isinstance(exc, psutil.NoSuchProcess) else str(exc)
            self.stop(f'自动登录停止：{reason}')
            self.refresh()
            return
        user = self.rows[key].get('user', '') if key else ''
        self.note.configure(text=f'{user} · {status}')
        self._steps = steps
        self.job = self.after(delay, self.run_steps, steps)
        self._update_batch_controls()

    def _after_login(self, key):
        """Start the hidden script panel and minimize the logged-in game."""
        row = self.rows.get(key) or {}
        binding = row.get('binding')
        if not (isinstance(binding, list) and len(binding) >= 3):
            return ['游戏窗口信息不可用']
        issues = []
        starter = getattr(self, '_start_panel_callback', None)
        if callable(starter):
            try:
                starter(
                    int(binding[0]),
                    show=bool(row.get('show_panel')),
                    range_farm=bool(row.get('range_farm')),
                    sweep=bool(row.get('sweep')),
                )
            except Exception as exc:
                from app.core.logging import disk_log_exception

                disk_log_exception('自动登录启动脚本面板', exc)
                issues.append(f'脚本面板启动失败：{exc}')
        try:
            window_action(binding, 'minimize')
        except Exception as exc:
            from app.core.logging import disk_log_exception

            disk_log_exception('自动登录最小化游戏窗口', exc)
            issues.append(f'游戏窗口最小化失败：{exc}')
        return issues

    def steps(self, row):
        pid, created, _ = row['binding']
        deadline = monotonic() + 60
        while not row['binding'][2]:
            if monotonic() >= deadline:
                raise ValueError('等待窗口超时')
            yield 500, '等待游戏窗口'
        binding = row['binding']

        def verify():
            if row.get('binding') != binding or binding[:2] != [pid, created]:
                raise ValueError('游戏进程已变化')
            checked(binding)

        verify()
        original_role = row.get('role')
        try:
            yield from game_login.login_via_bridge(row, verify)
        finally:
            if row.get('role') != original_role:
                self._write_store()

    @staticmethod
    def _reuse_binding(row):
        b = row.get('binding')
        if not (isinstance(b, list) and len(b) >= 3):
            return False
        try:
            proc = psutil.Process(b[0])
            if proc.name().casefold() not in NAMES or proc.create_time() != b[1]:
                return False
            if b[2]:
                checked(b)
                return True
            current = identify(proc)
            if current[2]:
                row['binding'] = current
            return True
        except (ValueError, OSError, psutil.Error):
            return False

    def launch(self):
        if not self.queue:
            self.stop()
            return
        key = self.queue[0]
        row = self.rows[key]
        before = list(row.get('binding') or [])
        try:
            if not self._reuse_binding(row):
                executable = resolve_game_executable()
                proc = psutil.Popen([str(executable)], cwd=str(executable.parent))
                row['binding'] = identify(proc)
                self._logged_in.discard(key)
            if row.get('binding') != before:
                self._write_store()
            steps = self.steps(row)
            self._steps = steps
            self.run_steps(steps)
        except (OSError, ValueError, RuntimeError, TimeoutError, psutil.Error) as exc:
            self._logged_in.discard(key)
            self.stop(f'启动登录失败：{exc}')

    def manage_window(self, key, action):
        if not self._is_logged(key) or key not in self.rows:
            messagebox.showinfo('账号管理', '该账号当前未登录', parent=self)
            return
        binding = self.rows[key].get('binding')
        try:
            window_action(binding, action)
        except (ValueError, OSError, psutil.Error) as exc:
            messagebox.showerror('窗口操作失败', str(exc), parent=self)
            self.refresh()
            return
        if action == 'hide':
            self.note.configure(text='已隐藏游戏窗口；右键账号可重新显示')
        elif action == 'show':
            self.note.configure(text='已显示并恢复游戏窗口')
        else:
            self._logged_in.discard(key)
            self.note.configure(text='已请求关闭游戏窗口')
            self.after(800, self.refresh)

    def _run_window_batch(self, keys, action):
        succeeded = []
        failed = []
        for key in keys:
            try:
                window_action(self.rows[key].get('binding'), action)
            except (ValueError, OSError, psutil.Error) as exc:
                user = self.rows[key].get('user', '')
                failed.append(f'{user}（{exc}）')
            else:
                succeeded.append(key)
        if action == 'close':
            self._logged_in.difference_update(succeeded)
        return succeeded, failed

    def close_selected_windows(self):
        keys = [key for key in self._checked_keys() if key in self._logged_in]
        if not keys:
            self.note.configure(text='关闭选择：所选账号中没有已登录账号')
            return False
        succeeded, failed = self._run_window_batch(keys, 'close')
        note = f'已向 {len(succeeded)} 个所选已登录账号请求关闭游戏窗口'
        if failed:
            note += f'；{len(failed)} 个失败：' + '、'.join(failed)
        self.note.configure(text=note)
        self._update_batch_controls()
        if succeeded:
            self.after(800, self.refresh)
        return bool(succeeded)

    def hide_all_windows(self):
        keys = [key for key in self.tree.get_children() if key in self._logged_in]
        if not keys:
            self.note.configure(text='全部隐藏：当前没有已登录账号')
            return False
        succeeded, failed = self._run_window_batch(keys, 'hide')
        note = f'已隐藏 {len(succeeded)} 个已登录账号的游戏窗口'
        if failed:
            note += f'；{len(failed)} 个失败：' + '、'.join(failed)
        self.note.configure(text=note)
        self._update_batch_controls()
        return not failed
