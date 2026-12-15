# -*- coding: utf-8 -*-
"""只读确认角色坐骑状态，谨慎调用一次游戏内 E 键。"""
from __future__ import annotations

import json
from typing import Any, Callable


class TaskMount:
    def __init__(self, pm: Any, bridge: Any, stop: Any, log: Callable[[str], None]):
        self.pm, self.bridge, self.stop, self.log = pm, bridge, stop, log
        self.disabled = False
        self._component_class = 0
        self._unit_class = 0

    def _state(self, scene: int, hero: int) -> bool:
        from tools.mail_object_reader import _read, _read_ptr
        from tools.task_live_reader import _dictionary_entries

        if not self._component_class:
            info = json.loads(self.bridge.reflect_class('Sining.UMountControlComponent'))
            self._component_class = int(info.get('class_address') or '0', 0)
            fields = {f['name']: f['offset'] for f in info.get('fields', [])}
            if (info.get('class') != 'UMountControlComponent' or
                    fields.get('<Unit>k__BackingField') != 80 or fields.get('MountUnit') != 88):
                raise RuntimeError('坐骑组件结构不匹配')
        if not self._unit_class:
            info = json.loads(self.bridge.reflect_class('Sining.Unit'))
            self._unit_class = int(info.get('class_address') or '0', 0)
        if (_read_ptr(self.pm, scene + 104) != hero or
                _read_ptr(self.pm, hero) != self._unit_class):
            raise RuntimeError('角色或场景已变化')
        matches = []
        for _, component in _dictionary_entries(self.pm, _read_ptr(self.pm, hero + 64)):
            if (_read_ptr(self.pm, component) == self._component_class and
                    _read_ptr(self.pm, component + 80) == hero and
                    _read_ptr(self.pm, component + 56) == scene):
                matches.append(component)
        if len(matches) != 1:
            raise RuntimeError('未找到唯一的角色坐骑组件')
        raw = _read(self.pm, matches[0] + 88, 8)
        if not raw or len(raw) != 8:
            raise RuntimeError('无法读取骑乘状态')
        mount = int.from_bytes(raw, 'little')
        if mount and _read_ptr(self.pm, mount) != self._unit_class:
            raise RuntimeError('坐骑对象无效')
        return bool(mount)

    def is_mounted(self, scene: int, hero: int) -> bool:
        """只读骑乘状态，不发送坐骑切换请求。"""
        return self._state(scene, hero)

    def ensure_mounted(self, scene: int, hero: int) -> None:
        if self.disabled or self.stop.is_set():
            return
        try:
            if self._state(scene, hero) or self.stop.is_set():
                return
            # 发送结果不明确时绝不重复切换，避免误下马。
            self.disabled = True
            self.bridge.mount_toggle(scene_address=scene)
            for _ in range(15):
                if self.stop.wait(0.2):
                    return
                if self._state(scene, hero):
                    self.disabled = False
                    self.log('自动寻路：已上马')
                    return
            self.log('自动寻路：上马请求未确认，本次运行不再自动切换坐骑')
        except Exception as exc:  # noqa: BLE001
            self.disabled = True
            self.log(f'自动寻路：无法确认或执行上马（{exc}），本次运行不再自动切换坐骑')


class FarmMount(TaskMount):
    """逐 tick 确认上马，避免等待坐骑时阻塞挂机和躲避。

    切换结果未确认时不永久放弃：先按当前坐骑状态复核，确认仍在地上就
    等冷却后重试，否则长距离赶路会一直步行（挂机/寻路的实际反馈）。
    攻击范围内的下马也走同一套确认/退避，避免连续按 E 又骑回去。
    """

    CONFIRM_SECONDS = 3.0
    RETRY_SECONDS = 8.0
    RETRY_MAX_SECONDS = 30.0
    DISMOUNT_MAX_FAILURES = 2

    def __init__(self, pm: Any, bridge: Any, stop: Any, log: Callable[[str], None]):
        super().__init__(pm, bridge, stop, log)
        self.pending: tuple[int, int, float] | None = None
        self.retry_at = 0.0
        self.failures = 0
        self._log_at = 0.0
        self.dismount_pending: tuple[int, int, float] | None = None
        self.dismount_retry_at = 0.0
        self.dismount_failures = 0
        self.dismount_unsupported = False

    def tick(self, scene: int, hero: int, now: float) -> bool:
        """返回是否仍在等待结果；超时只退避，确认未上马后仍会重试。"""
        if self.disabled or self.stop.is_set():
            return False
        try:
            if self.pending and self.pending[:2] != (scene, hero):
                # 场景/角色已换：上一次切换的结果无从确认，冷却后再试。
                self.pending = None
                self._defer(now, '上马结果未确认')
            if self._state(scene, hero):
                if self.pending:
                    self.log('已确认上马')
                self.pending = None
                self.failures = 0
                self.retry_at = 0.0
                return False
            if self.pending:
                if now >= self.pending[2]:
                    self.pending = None
                    self._defer(now, '上马请求未确认')
                return self.pending is not None
            if now < self.retry_at:
                return False
            # 派发前标记待确认：确认期内不重复按键，避免一按上马一按下马。
            self.pending = (scene, hero, now + self.CONFIRM_SECONDS)
            self.bridge.mount_toggle(scene_address=scene)
            return True
        except Exception as exc:  # noqa: BLE001
            self.pending = None
            if '上马需要重启游戏' in str(exc) or '不支持' in str(exc):
                self.disabled = True
                self.log(f'无法执行上马（{exc}），本次运行按步行处理')
                return False
            self._defer(now, f'无法确认或执行上马（{exc}）')
            return False

    def _defer(self, now: float, message: str) -> None:
        self.failures += 1
        delay = min(self.RETRY_MAX_SECONDS,
                    self.RETRY_SECONDS * 2 ** min(self.failures - 1, 2))
        self.retry_at = now + delay
        if now - self._log_at >= 15.0:
            self._log_at = now
            self.log(f'{message}，{delay:.0f}s 后重试')

    def ensure_dismounted(self, scene: int, hero: int, now: float, *,
                          interrupt_mount: bool = False) -> bool:
        """攻击范围内确保下马；返回 True 表示等游戏确认，本轮先别出手。

        只在确认骑乘时按一次 E，确认期/退避期内不重复按键，防止再按一次
        反而骑回去；连续失败后按骑乘状态继续攻击，不能一直站着不打。
        反击可打断待确认的上马：按真实骑乘状态决定是否下马，不再等待上马超时。
        """
        if interrupt_mount and self.pending:
            self.pending = None
            self.retry_at = max(self.retry_at, now + self.RETRY_SECONDS)
        if (self.disabled or self.dismount_unsupported or self.stop.is_set()
                or self.pending):
            return False
        try:
            if self.dismount_pending:
                if self.dismount_pending[:2] != (scene, hero):
                    self.dismount_pending = None
                    self.dismount_retry_at = now + 2.0
                    return False
                if not self._state(scene, hero):
                    self.dismount_pending = None
                    self.dismount_failures = 0
                    self.log('已下马')
                    return False
                if now < self.dismount_pending[2]:
                    return True
                self.dismount_pending = None
                self._give_up_dismount(now, '下马请求未确认')
                return False
            if not self._state(scene, hero):
                self.dismount_failures = 0
                return False
            if now < self.dismount_retry_at:
                return False
            self.dismount_pending = (scene, hero, now + self.CONFIRM_SECONDS)
            self.bridge.mount_toggle(scene_address=scene)
            return True
        except Exception as exc:  # noqa: BLE001
            self.dismount_pending = None
            self._give_up_dismount(now, f'无法下马（{exc}）')
            return False

    def _give_up_dismount(self, now: float, message: str) -> None:
        self.dismount_failures += 1
        if self.dismount_failures >= self.DISMOUNT_MAX_FAILURES:
            self.dismount_unsupported = True
            self.log(f'{message}，本次运行按骑乘状态继续攻击')
            return
        delay = min(self.RETRY_MAX_SECONDS,
                    self.RETRY_SECONDS * 2 ** (self.dismount_failures - 1))
        self.dismount_retry_at = now + delay
        self.log(f'{message}，{delay:.0f}s 后重试')

    def cancel_pending(self) -> None:
        if self.pending:
            self.pending = None
            self.disabled = True
            self.log('上马结果未确认，本次运行不再切换坐骑')
