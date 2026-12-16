# -*- coding: utf-8 -*-
"""Bridge-driven game login steps used by the account queue."""
from functools import lru_cache
from time import monotonic

UI_POLL_DELAY_MS = 500
UI_STABLE_DELAY_MS = 1000
UI_STABLE_CHECKS = 3
UI_WAIT_SECONDS = 180.0
ROLE_INDEX_MIN = 1
ROLE_INDEX_MAX = 3
FALLBACK_REALM_NAMES = {
    1: '出入•巩固', 2: '出入•筑基', 3: '出入•周天',
    4: '后天•修身', 5: '后天•锻骨', 6: '后天•练筋',
    7: '先天•洗髓', 8: '先天•轻身', 9: '先天•通脉',
    10: '宗师•真意', 11: '宗师•金刚', 12: '宗师•入微',
    13: '天人合一•观山', 14: '天人合一•听风', 15: '天人合一•万物',
    16: '死关•坐忘', 17: '死关•明心', 18: '死关•悟道',
    19: '破碎虚空•道劫', 20: '破碎虚空•合道',
    21: '破碎虚空•超脱', 22: '破碎虚空•炼虚',
}

_TRANSIENT_UI_STATE_ERRORS = (
    'game main thread unavailable',
    'main-thread dispatch timed out before execution',
    'fairygui scene became unstable',
)


def _transient_ui_state_error(exc):
    """Return whether a read-only state probe can safely be polled again.

    Handshake completion can precede Unity's main-thread registration. During
    loading and scene transitions the read can also lose its FairyGUI root for
    a moment. A timed-out read is safe to retry as well because the next
    bridge call waits for any still-pending read before sending a new one.
    """
    if isinstance(exc, TimeoutError):
        return True
    message = str(exc).casefold()
    return any(marker in message for marker in _TRANSIENT_UI_STATE_ERRORS)


def _wait_ui_stage(bridge, verify, accepted, deadline, status):
    """Poll bridge UI state through Tk's generator scheduler.

    A title or server page is a normal manual step, not a failed bridge call.
    `status` may inspect the current stage so the account window explains which
    action the game is waiting for instead of repeating a generic timeout hint.
    """
    last = 'loading'
    while True:
        verify()
        try:
            state = bridge.ui_state(timeout=10.0)
        except Exception as exc:
            if not _transient_ui_state_error(exc):
                raise
            message = status(last) if callable(status) else status
            if monotonic() >= deadline:
                raise ValueError(f'{message}超时（当前阶段：{last}）') from exc
            yield UI_POLL_DELAY_MS, message
            continue
        stage = str(state.get('stage') or 'unknown')
        if stage in accepted:
            return state
        last = stage
        message = status(stage) if callable(status) else status
        if monotonic() >= deadline:
            raise ValueError(f'{message}超时（当前阶段：{last}）')
        yield UI_POLL_DELAY_MS, message


def _entry_status(stage):
    if stage == 'loading':
        return '等待游戏主界面加载'
    if stage == 'title':
        return '准备点击标题页“登录”'
    if stage == 'server_select':
        return '已进入区服页，准备点击“开始游戏”'
    return f'等待账密登录弹窗（当前阶段：{stage}）'


def _opened_login_status(stage):
    if stage == 'title':
        return '已点击标题页“登录”，等待账密页'
    return _entry_status(stage)


def _response_status(stage):
    if stage == 'login':
        return '已提交账密，等待登录公告（当前仍在账密页）'
    if stage == 'server_select':
        return '登录请求已完成，等待登录公告出现后再开始游戏'
    if stage == 'title':
        return '等待登录公告，游戏暂时返回标题页'
    return f'等待登录公告出现（当前阶段：{stage}）'


def _after_notice_status(stage):
    if stage == 'loading':
        return '公告已关闭，等待界面加载'
    if stage == 'title':
        return '公告已关闭，等待重新进入登录流程'
    if stage == 'server_select':
        return '登录公告已关闭，准备点击“开始游戏”'
    if stage == 'login':
        return '公告已关闭，等待重新进入账密页'
    return f'公告已关闭，等待界面响应（当前阶段：{stage}）'


def _server_start_status(stage):
    if stage == 'server_select':
        return '已点击“开始游戏”，等待网络响应与角色页'
    if stage in ('loading', 'title'):
        return f'开始游戏请求已派发，等待游戏进入角色页（当前阶段：{stage}）'
    return f'等待角色页响应（当前阶段：{stage}）'


def _close_notice(bridge, verify):
    verify()
    closed = bridge.ui_close_notice()
    if not closed.get('clicked'):
        raise ValueError('桥接未能关闭登录后的公告')


@lru_cache(maxsize=1)
def realm_names():
    """Load the game's localized realm names, retaining a bundled fallback."""
    names = dict(FALLBACK_REALM_NAMES)
    try:
        from tools.collection_points import _decode_msg, _entries
        from tools.npc_dialog_config import _resolve_config

        path = _resolve_config(None, 'RealmConfigData.bytes')
        if path is None:
            return names
        for entry in _entries(path.read_bytes()):
            realm_id = 0
            label = ''
            for field, wire, value in _decode_msg(entry, 0, len(entry)):
                if field == 1 and wire == 0:
                    realm_id = int(value)
                elif field == 2 and wire == 2:
                    try:
                        label = value.decode('utf-8')
                    except UnicodeDecodeError:
                        label = ''
            if realm_id and label:
                names[realm_id] = label
    except (OSError, ValueError, TypeError, ImportError):
        pass
    return names


def normalize_role_index(value):
    """Validate and return the configured one-based role slot in the 1..3 range."""
    if isinstance(value, bool):
        raise ValueError('角色序号必须是 1-3')
    try:
        index = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError('角色序号必须是 1-3') from exc
    if not ROLE_INDEX_MIN <= index <= ROLE_INDEX_MAX:
        raise ValueError('角色序号必须是 1-3')
    return index


def realm_display_name(realm, *, names=None):
    """Convert the integer role realm to its localized client name."""
    mapping = realm_names() if names is None else names
    try:
        key = int(realm)
    except (TypeError, ValueError):
        return str(realm or '')
    return str(mapping.get(key, key))


def format_role_summary(role, *, names=None):
    """Format the role snapshot fields backfilled into the account record."""
    name = str(role.get('name') or '').strip()
    realm = role.get('realm')
    vitality = role.get('vitality')
    realm_label = realm_display_name(realm, names=names)
    return f'{name} {realm_label}（{vitality}）'


def login_via_bridge(row, verify, *, timeout=UI_WAIT_SECONDS):
    """Log in one automatically launched or already running game through the bridge.

    All clicks and text input stay on the game's main thread through the native
    UI bridge. Every network transition is polled with a generous shared
    deadline, so transient loading or slow responses do not fail a login.
    """
    from memory.xyjz_bridge import ensure_bridge

    pid = int(row['binding'][0])
    user = str(row.get('user') or '')
    password = str(row.get('password') or '')
    configured_role = normalize_role_index(row.get('role_index', 1))
    if not user or not password:
        raise ValueError('自动登录需要填写账号和密码')

    yield 100, '连接游戏桥接'
    bridge, _info = ensure_bridge(pid)
    try:
        deadline = monotonic() + max(0.0, float(timeout))
        state = yield from _wait_ui_stage(
            bridge, verify,
            {'title', 'login', 'notice', 'server_select', 'role_select', 'game'},
            deadline, _entry_status)

        # Advance from whichever page a newly launched or reused process is
        # on. A single action per state avoids duplicate submissions while a
        # slow network response keeps reporting the previous UI stage.
        while True:
            stage = state.get('stage')
            if stage == 'game':
                verify()
                yield 1500, '账号已进入游戏'
                return
            if stage == 'role_select':
                break

            if stage == 'notice':
                _close_notice(bridge, verify)
                yield 500, '已关闭公告，等待界面响应'
                state = yield from _wait_ui_stage(
                    bridge, verify,
                    {'title', 'login', 'server_select', 'role_select', 'game'},
                    deadline, _after_notice_status)
                continue

            if stage == 'title':
                verify()
                opened = bridge.ui_open_login()
                if not opened.get('clicked'):
                    raise ValueError('桥接未能点击标题页“登录”按钮')
                yield 300, '已点击标题页“登录”，等待账密页'
                state = yield from _wait_ui_stage(
                    bridge, verify,
                    {'login', 'notice', 'server_select', 'role_select', 'game'},
                    deadline, _opened_login_status)
                continue

            if stage == 'login':
                verify()
                submitted = bridge.ui_login(account=user, password=password)
                if not submitted.get('filled') or not submitted.get('clicked'):
                    raise ValueError('桥接未能确认账密写入并触发登录')
                yield 500, '已通过桥接提交登录'
                # The login notice can appear later than the server page and
                # may be preceded by slow network polling. Do not start the
                # game until the notice has actually been observed and closed.
                state = yield from _wait_ui_stage(
                    bridge, verify,
                    {'notice'},
                    deadline, _response_status)
                continue

            if stage == 'server_select':
                verify()
                started = bridge.ui_start_game()
                if not started.get('clicked'):
                    raise ValueError('桥接未能点击区服页“开始游戏”按钮')
                yield 500, '已点击“开始游戏”，等待网络响应与角色页'
                state = yield from _wait_ui_stage(
                    bridge, verify, {'notice', 'role_select', 'game'}, deadline,
                    _server_start_status)
                continue

            raise ValueError(f'无法从当前阶段继续登录：{stage}')

        verify()
        roles = [item for item in (state.get('roles') or [])
                 if isinstance(item, dict)]
        if not roles:
            raise ValueError('角色页没有可进入的角色')
        role_index = configured_role - 1
        if role_index >= len(roles):
            raise ValueError(f'角色页只有 {len(roles)} 个角色，无法选择第 {configured_role} 个')
        selected = bridge.ui_select_role(index=role_index)
        if not selected.get('selected'):
            raise ValueError(f'桥接未能确认选中第 {configured_role} 个角色')
        chosen = roles[role_index]
        row['role'] = format_role_summary(chosen)
        chosen_name = str(selected.get('name') or chosen.get('name') or '').strip()
        status = f'已选择第 {configured_role} 个角色'
        yield 500, f'{status} {chosen_name}' if chosen_name else status

        verify()
        entered = bridge.ui_enter_game()
        if not entered.get('dispatched'):
            raise ValueError('桥接未能派发进入游戏')
        yield 800, '已派发进入游戏，等待场景加载'
        state = yield from _wait_ui_stage(
            bridge, verify, {'game'}, deadline,
            '等待进入游戏（区服维护或拒绝进入时会保持原界面）')
        # Entering the game scene is followed by local loading/setup. Do not
        # report completion or trigger account-side actions until repeated
        # observations confirm that the game stage has stayed stable.
        stable_checks = 0
        while stable_checks < UI_STABLE_CHECKS:
            yield (
                UI_STABLE_DELAY_MS,
                f'已进入游戏，确认界面稳定（{stable_checks + 1}/{UI_STABLE_CHECKS}）',
            )
            state = yield from _wait_ui_stage(
                bridge, verify, {'game'}, deadline, '等待游戏界面稳定')
            stable_checks += 1
        yield 1500, '已进入游戏'
    finally:
        bridge.close()


__all__ = [
    'UI_POLL_DELAY_MS', 'UI_WAIT_SECONDS', 'format_role_summary',
    'login_via_bridge', 'normalize_role_index', 'realm_display_name', 'realm_names',
]
