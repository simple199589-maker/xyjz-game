# -*- coding: utf-8 -*-
"""Boss and elite skill avoidance for the farming loop."""
from __future__ import annotations

import math
import time
import uuid
from typing import Any, Callable

from tools import aimed_skill_geometry as aimed
from tools.dodge_routes import distance_to_leg, read_route
from tools.skill_dodge import (
    BOSS_LARGE_CIRCLES, EXIT_MARGIN, IGNORE_DODGE_SKILLS, MARGIN, SkillDodge, classify_shape,
)


# 这组 Boss 圆形预警按施法者位置判断；脚下炸弹使用独立落点。
BOSS_CENTERED_CIRCLES = {541142, 541144, 541154, 541162, 541164} | BOSS_LARGE_CIRCLES
# 客户端短距离牵引常在目标前约半米停止；规划点留出这段距离，
# 实际出圈仍用原有安全阈值，回读已安全就立即停下。
WALK_STOP_RESERVE = 0.65
# Probe past the short exit when A* snaps the requested goal back inside the
# warning. The planner still cuts the returned path at the first safe point.
RECT_PROBE_RESERVES = (0.3, 1.4)


class FarmDodge(SkillDodge):
    def __init__(self, catalog: Any, log: Any = None, capture: Any = None,
                 training: Any = None, *, allowed: Callable[[], bool] | None = None) -> None:
        super().__init__(catalog, log)
        self._capture = capture
        self._allowed = allowed
        self.boss_config_ids: set[int] = set()
        self._route_attempt_at = 0.0
        self._recent_effect_positions: dict[int, tuple[float, tuple]] = {}
        self._effect_cache_scene = 0
        self._route_probe_offset = 0
        self._route_probe_context: tuple | None = None
        self._corner_join_cache: tuple | None = None
        self.last_escape_completed = 0.0
        self.boss_metadata: dict[int, dict] = {}
        self._training = training
        self._training_run = uuid.uuid4().hex
        self._training_sequence = 0
        self._training_samples: dict[str, dict] = {}
        self.samples_own_health = True
        self._training_health: tuple | None = None
        self._training_health_at = 0.0
        from app.core.farm_roll import FarmRoll
        self._roll = FarmRoll(self)
        self._roll_covering: list = []

    def _refresh_player(self, pm: Any, bridge: Any) -> Any:
        position = super()._refresh_player(pm, bridge)
        if position is not None:
            self._player = position
        return position

    def _actions_allowed(self) -> bool:
        # 离线回放不绑定 live session；正式后台每次执行动作前核对当前挂机开关。
        return self._allowed is None or (self._enabled and self._allowed())

    def _watch_once(self) -> None:
        super()._watch_once()
        if not self._actions_allowed() or not self._training_samples:
            return
        now = time.monotonic()
        with self._lock:
            # 主战斗循环躲避时会让出执行权，血量证据由看门线程只读采样。
            if now - self._training_health_at >= 0.25:
                self._training_health_at = now
                position = self._refresh_player(self._pm, self._bridge)
                try:
                    from tools.live_combat import read_unit_health
                    health = read_unit_health(self._pm, self._hero) if self._hero else None
                    if health and 0 <= health[0] <= health[1] and health[1] > 0:
                        previous = self._training_health
                        self._training_health = (self._scene, *health)
                        if previous and previous[0] == self._scene:
                            self.observe_damage(position, previous[1], health[0], health[1])
                        for sample in self._training_samples.values():
                            sample['health_samples'] += 1
                            self._training_emit(sample, 'health', position, now, health=health)
                except Exception:  # 读取失败保留未知，不能推断为未受伤。
                    self._training_health = None
                self._training_observe(position, now)

    def _on_player_dead(self) -> None:
        self._roll.reset()
        self._training_flush('player_dead')
        super()._on_player_dead()

    def stop(self) -> None:
        super().stop()
        self._roll.reset()

    def _training_assessment(self, zone: dict, player: Any) -> dict:
        center = aimed.world_point(zone.get('center')) or aimed.world_point(zone.get('player_center'))
        position = aimed.world_point(player)
        covered = self._zone_escape(position, center, dict(zone))[0] if center and position else None
        uncertain = bool(covered is None or zone.get('farm_unknown_direction')
                         or zone.get('farm_target_unknown') or zone.get('fallback')
                         or zone.get('farm_timing_estimated')
                         or zone.get('generic') or zone.get('farm_center_source') in
                         ('unit_fallback', 'recent_effect_estimate'))
        return {'predicted_covered': covered, 'uncertain': uncertain,
                'coverage_basis': 'dodge_geometry_with_safety_margin',
                'geometry': {key: zone.get(key) for key in (
                    'shape', 'radius', 'length', 'width', 'axis', 'targeted', 'exit_margin',
                    'farm_center_source', 'aim_axis_source', 'recognition_source',
                    'farm_target_id', 'farm_target_relation', 'farm_target_position',
                    'farm_timing_estimated')},
                'center': center, 'expected_hit_at': zone.get('farm_training_hit_at', zone.get('hit_at'))}

    def _training_emit(self, sample: dict, kind: str, player: Any, now: float, **fields: Any) -> None:
        if not self._training:
            return
        try:
            self._training({'kind': kind, 'sample_id': sample['id'],
                            'scene_address': sample['scene'], 'observed_at': now,
                            'skill_id': sample['skill_id'],
                            'skill_name': sample['skill_name'],
                            'source_address': sample['source_address'],
                            'boss': sample['boss'], **fields}, player)
        except Exception:  # 训练记录不能阻断实际躲避。
            pass

    def _training_register(self, zone: dict, player: Any, now: float, **signal: Any) -> None:
        if not self._training:
            return
        sample_id = zone.get('farm_sample_id')
        sample = self._training_samples.get(sample_id)
        if sample is None:
            if not self._training_samples:
                self._training_health = None
                self._training_health_at = 0.0
            self._training_sequence += 1
            sample_id = f'{self._training_run}:{self._training_sequence}'
            zone['farm_sample_id'] = sample_id
            sample = {'id': sample_id, 'zone': zone, 'scene': self._scene,
                      'skill_id': zone.get('skill_id'), 'skill_name': zone.get('label'),
                      'source_address': zone.get('source_address'),
                      'boss': dict(self.boss_metadata.get(int(zone.get('source_address') or 0), {})),
                      'first_seen': now, 'sampled_at': now, 'damage': [], 'at_hit': None,
                      'health_samples': 0}
            # 上限只影响训练记录，不影响预警或走位。
            if len(self._training_samples) >= 256:
                oldest = next(iter(self._training_samples))
                self._training_finish(self._training_samples.pop(oldest), player, now, 'sample_limit')
            self._training_samples[sample_id] = sample
        sample['zone'] = zone
        self._training_emit(sample, 'recognized', player, now,
                            assessment=self._training_assessment(zone, player), signal=signal)

    def _training_finish(self, sample: dict, player: Any, now: float, reason: str) -> None:
        self._training_emit(sample, 'outcome', player, now, reason=reason,
                            assessment_at_expected_hit=sample['at_hit'],
                            last_assessment=self._training_assessment(sample['zone'], player),
                            correlated_health_drops=sample['damage'],
                            health_samples=sample['health_samples'],
                            confirmed_skill_hit=None,
                            result_basis='geometry_and_health_timeline; damage_source_unconfirmed')

    def _training_observe(self, player: Any, now: float) -> None:
        for sample_id, sample in list(self._training_samples.items()):
            hit_at = float(sample['zone'].get('farm_training_hit_at')
                           or sample['zone'].get('hit_at') or sample['first_seen'] + 3.0)
            if sample['scene'] != self._scene or now > hit_at + 1.25:
                if self._training_samples.pop(sample_id, None) is not None:
                    self._training_finish(sample, player, now,
                                          'scene_changed' if sample['scene'] != self._scene else 'observation_complete')
                continue
            assessment = self._training_assessment(sample['zone'], player)
            if abs(now - hit_at) <= 0.25 and (sample['at_hit'] is None or
                    abs(now - hit_at) < abs(sample['at_hit']['observed_at'] - hit_at)):
                sample['at_hit'] = {'observed_at': now, 'player': player, **assessment}
            if now - sample['sampled_at'] >= 0.25:
                sample['sampled_at'] = now
                self._training_emit(sample, 'position', player, now, assessment=assessment)

    def observe_damage(self, player: Any, previous: int, current: int, maximum: int) -> None:
        now = time.monotonic()
        if current >= previous:
            return
        with self._lock:
            for sample in self._training_samples.values():
                hit_at = float(sample['zone'].get('farm_training_hit_at')
                               or sample['zone'].get('hit_at') or sample['first_seen'] + 3.0)
                if sample['scene'] == self._scene and sample['first_seen'] <= now <= hit_at + 1.25:
                    damage = {'observed_at': now, 'previous': previous, 'current': current,
                              'maximum': maximum, 'player': player, 'source_confirmed': False}
                    sample['damage'].append(damage)
                    self._training_emit(sample, 'health_drop', player, now, damage=damage)

    def set_enabled(self, enabled: bool) -> None:
        super().set_enabled(enabled)
        if not enabled:
            self._roll.reset()
            self._training_flush('disabled')

    def _training_flush(self, reason: str) -> None:
        pending, self._training_samples = self._training_samples, {}
        self._training_health = None
        now = time.monotonic()
        for sample in pending.values():
            self._training_finish(sample, self._player, now, reason)

    def _is_boss(self, config_id: int, **kwargs: Any) -> bool:
        return config_id in self.boss_config_ids or super()._is_boss(config_id, **kwargs)

    def _scan_units(self, pm: Any, units: list, now: float, player: Any = None) -> None:
        # 主循环的位置可能落后数秒。目标脚下技能必须使用扫描时的渲染坐标，
        # 否则会把圆心固定在角色已经离开的旧位置。
        current = self._refresh_player(pm, self._bridge)
        if current is not None:
            player = current
            self._player = current
        super()._scan_units(pm, units, now, player)

    def _reset_effect_cache_on_scene_change(self) -> None:
        if self._scene != self._effect_cache_scene:
            self._recent_effect_positions.clear()
            self._effect_cache_scene = self._scene

    def _farm_direction(self, zone: dict, cast: dict, origin: Any, facing: Any,
                        source_position: Any, previous_axis: Any = None,
                        previous_source: str = '') -> None:
        # 方向只取真实施法消息、目标位置或模型朝向，不假设 Boss 对着自己。
        anchor = aimed.world_point(zone.get('farm_origin')) or aimed.world_point(origin) or aimed.world_point(source_position)
        target_id = int(cast.get('target_id') or 0)
        target = aimed.world_point(self._positions_by_id.get(target_id)) if target_id else None
        message = aimed.normalized_axis(cast.get('dir_x'), cast.get('dir_z'))
        target_axis = aimed.axis_toward(anchor, target)
        model_axis = aimed.normalized_axis(*facing) if facing else None
        axis = message or previous_axis or target_axis or model_axis
        source = ('技能消息' if message or (previous_axis and previous_source == '技能消息') else
                  previous_source if previous_axis else '施法目标位置' if target_axis else
                  '模型朝向' if model_axis else '未知')
        # 方向和模型坐标都缺失时，单位坐标可能是旧位置；保守扩展
        # 未知方向的判断半径，拿到可信方向后立即还原。
        if axis is None and aimed.world_point(origin) is None:
            zone.setdefault('farm_base_radius', float(zone['radius']))
            zone['radius'] = zone['farm_base_radius'] + 1.5
        elif zone.get('farm_base_radius') is not None:
            zone['radius'] = zone.pop('farm_base_radius')
        zone.update(aimed_geometry=True, center=anchor, source_position=anchor,
                    player_center=None, targeted=False, axis=axis, farm_origin=anchor,
                    farm_unknown_direction=axis is None, retain_outside=True,
                    cast_origin_source='施法者位置', aim_axis_source=source)
        zone.setdefault('farm_center_source', 'model' if aimed.world_point(origin) else 'unit_fallback')
        if zone.get('shape') == 'fan':
            zone.pop('verified_fan_axis', None)
            zone.pop('verified_fan_half_angle_deg', None)
            angle = float(zone.get('width') or 0)
            if axis and 0 < angle <= 180:
                zone.update(verified_fan_axis=axis, verified_fan_half_angle_deg=angle / 2)

    def _register_cast(self, pm: Any, cast: dict, source_position: Any, now: float,
                       player: Any = None, *, source_address: int = 0) -> None:
        self._reset_effect_cache_on_scene_change()
        skill_id = int(cast.get('skill_id') or 0)
        if skill_id in IGNORE_DODGE_SKILLS:
            # 与自动副本保持一致：狂化/溅射是不可规避的全屏伤害，
            # 范围挂机不能因为它暂停攻击或反复走位。
            self._log(f"忽略不可躲技能：系统编号={skill_id}，狂化/溅射不触发走位")
            return
        skill = self.catalog.skill(skill_id)
        if skill is None:
            return
        shape = classify_shape(getattr(skill, 'shape_params', ()))[0]
        existing = {key: (zone.get('axis'), zone.get('aim_axis_source', ''))
                    for key, zone in self._zones.items() if zone.get('cast_zone')
                    and zone.get('skill_id') == skill_id and zone.get('source_address') == source_address}
        before = set(self._zones)
        super()._register_cast(pm, cast, source_position, now, player, source_address=source_address)
        for key, zone in self._zones.items():
            if not (zone.get('cast_zone') and zone.get('skill_id') == skill_id
                    and zone.get('source_address') == source_address
                    and now <= float(zone.get('hit_at') or 0) + 0.5):
                continue
            target_id = int(cast.get('target_id') or 0)
            hero_id = self._hero_id(pm) if target_id else 0
            target = aimed.world_point(player) if target_id and hero_id == target_id else (
                aimed.world_point(self._positions_by_id.get(target_id)) if target_id else None)
            if target_id and target is not None:
                self._positions_by_id[target_id] = target
            if target_id:
                zone.update(farm_target_id=target_id,
                            farm_target_relation=('self' if hero_id == target_id else 'other' if hero_id else 'unknown'),
                            farm_target_position=zone.get('farm_target_position') or target)
            if skill_id in BOSS_LARGE_CIRCLES:
                zone.update(stop_on_effect_gone=True, avoid_path=True, exit_margin=1.0)
            if shape == 'circle' and skill_id in BOSS_CENTERED_CIRCLES:
                if not zone.get('boss_anchored'):
                    origin, _ = self._caster_pose_reader.read(pm, self._bridge, source_address, source_position, now)
                    recent = self._recent_effect_positions.get(source_address)
                    estimated = recent[1] if recent and 0 <= now - recent[0] <= 8.0 else None
                    anchor = aimed.world_point(origin) or estimated or aimed.world_point(source_position)
                    zone['farm_center_source'] = 'model' if origin else 'recent_effect_estimate' if estimated else 'unit_fallback'
                    # 单位坐标可能是出生点；只有无法取得更新位置时扩大判断范围。
                    if zone['farm_center_source'] == 'unit_fallback' and skill_id in {541144, 541162, 541164}:
                        zone['farm_base_radius'] = zone['radius']
                        zone['radius'] = float(zone['radius']) + 2.5
                    zone.update(center=anchor, source_position=anchor, player_center=None,
                                targeted=False, boss_anchored=True, retain_outside=True)
            elif shape in ('rect', 'fan') or skill_id in aimed.AIMED_SKILLS:
                origin, facing = self._caster_pose_reader.read(pm, self._bridge, source_address, source_position, now)
                previous_axis, previous_source = existing.get(key, (None, ''))
                self._farm_direction(zone, cast, origin, facing, source_position, previous_axis, previous_source)
            elif zone.get('targeted') or zone.get('farm_target_unknown'):
                # 炸弹没有目标 ID 时仍预判本人脚下；明确指向其他人时按实际目标处理。
                if not target_id and zone.get('ground_bomb'):
                    target = aimed.world_point(player)
                # 动画没有目标信息时不能把普通目标圆强行放在玩家脚下。
                if not zone.get('farm_target_position_locked'):
                    zone.update(center=target, player_center=target, source_position=None,
                                targeted=bool(target), farm_target_unknown=target is None)
                    zone['farm_target_position_locked'] = target is not None
            self._log(f"挂机技能 {skill_id} 目标={target_id or '未知'} 方向={zone.get('aim_axis_source', '不适用')} 落点={zone.get('center')}")
            if key not in before:
                self._log_zone_recognition(zone, player, '出招动作' if cast.get('source') == 'anim' else '技能开始')
            self._training_register(zone, player, now, cast=dict(cast))
            if self._capture and (key not in before or target_id or cast.get('dir_x') or cast.get('dir_z')):
                self._capture({'kind': 'recognized_cast', 'cast': cast,
                               'source_position': source_position, 'source_address': source_address,
                               'farm_center': zone.get('center'), 'farm_center_source': zone.get('farm_center_source'), 'farm_axis': zone.get('axis'),
                               'farm_axis_source': zone.get('aim_axis_source'),
                               'farm_target_unknown': zone.get('farm_target_unknown', False)}, player)

    def _log_zone_recognition(self, zone: dict, player: Any, source: str) -> None:
        from tools.skill_recognition_log import skill_recognition
        center = aimed.world_point(zone.get('center')) or aimed.world_point(zone.get('player_center'))
        position = aimed.world_point(player)
        if center is None or position is None:
            coverage = '未知（位置缺失）'
        else:
            inside, _, _ = self._zone_escape(position, center, zone)
            uncertain = bool(zone.get('farm_unknown_direction') or zone.get('farm_target_unknown')
                             or zone.get('fallback') or zone.get('farm_center_source') in ('unit_fallback', 'recent_effect_estimate'))
            coverage = ('可能覆盖' if uncertain else '覆盖') if inside else ('可能不覆盖' if uncertain else '未覆盖')
        basis = zone.get('farm_center_source') or zone.get('cast_origin_source') or (
            '目标位置' if zone.get('targeted') else '特效或施法位置，待确认')
        direction = zone.get('aim_axis_source') or ('不适用' if zone.get('shape') == 'circle' else '未知')
        self._log(f"{skill_recognition(zone, source)}，范围依据={basis}，朝向={direction}，角色={coverage}")

    def _generic_zone(self, effect: dict, player: Any, hint: dict) -> float | None:
        # 未知普通特效可能是宠物、装饰或增益，不能仅凭靠近角色推断伤害。
        # 明确的红圈预警走父类 warning 分支；这里仅允许明确标为预警的特效。
        if not effect.get("is_warning"):
            return None
        return super()._generic_zone(effect, player, hint)

    def _register(self, effect: dict, source_position: Any, now: float,
                  player: Any = None, *, source_address: int = 0) -> None:
        self._reset_effect_cache_on_scene_change()
        hint = {}
        try:
            hint = self._effect_hint(str(effect.get('path') or ''), source_address)
            skill_id = int(hint.get('exact_skill_id') or 0)
        except Exception:  # noqa: BLE001
            skill_id = 0
        if skill_id in IGNORE_DODGE_SKILLS:
            self._log(f"忽略不可躲特效：系统编号={skill_id}，狂化/溅射不触发走位")
            return
        effect_position = aimed.world_point(effect.get('center')) or aimed.world_point(effect.get('unit_position'))
        if skill_id in BOSS_CENTERED_CIRCLES and source_address and effect_position:
            self._recent_effect_positions[source_address] = (now, effect_position)
        matched = next((zone for zone in self._zones.values()
                        if zone.get('cast_zone') and skill_id and zone.get('skill_id') == skill_id
                        and zone.get('source_address') == source_address
                        and now <= float(zone.get('hit_at') or 0) + 0.5), None)
        # A generic ground warning can belong to a different player's bomb.
        # The base handler removes all pending bomb casts, so retain them until
        # a unique spatial match confirms which cast this warning replaces.
        pending_bombs = {key: zone for key, zone in self._zones.items()
                         if zone.get('cast_zone') and zone.get('ground_bomb')
                         and now <= float(zone.get('hit_at') or 0) + 0.5}
        warning = bool(hint.get('warning'))
        bomb_match = None
        if warning and pending_bombs:
            anchor = (aimed.world_point(effect.get('center'))
                      or aimed.world_point(self._positions_by_id.get(int(effect.get('owner') or 0)))
                      or aimed.world_point(effect.get('unit_position')))
            if anchor is not None:
                matches = [(key, zone) for key, zone in pending_bombs.items()
                           if aimed.world_point(zone.get('player_center') or zone.get('center'))
                           and math.hypot(anchor[0] - (zone.get('player_center') or zone['center'])[0],
                                          anchor[2] - (zone.get('player_center') or zone['center'])[2]) <= 1.0]
                if len(matches) == 1:
                    bomb_match = matches[0][0]
        before = set(self._zones)
        super()._register(effect, source_position, now, player, source_address=source_address)
        if warning and pending_bombs:
            self._zones.update({key: zone for key, zone in pending_bombs.items() if key != bomb_match})
            zone = self._zones.get(int(effect.get('effect') or 0))
            if zone is not None and bomb_match is None:
                # The base class's unmatched cast anchor is not evidence of
                # this warning's location or radius.
                zone['player_center'] = None
                zone['targeted'] = False
                zone['radius'] = self._warning_radius(effect)

        added = set(self._zones) - before
        for key in added:
            zone = self._zones[key]
            if skill_id in BOSS_LARGE_CIRCLES:
                zone.update(stop_on_effect_gone=True, avoid_path=True, exit_margin=1.0)
                if matched:
                    zone['hit_at'] = min(zone['hit_at'], matched['hit_at'])
            linked = pending_bombs.get(bomb_match) if bomb_match is not None else matched
            if bomb_match is not None:
                # 只继承空间上唯一匹配的炸弹；公用红圈资源本身不能确定编号。
                zone.update(skill_id=linked['skill_id'], ground_bomb=True,
                            hit_at=min(zone['hit_at'], linked['hit_at']),
                            radius=max(zone['radius'], linked['radius']))
            zone['farm_timing_estimated'] = linked is None
            if linked and linked.get('farm_sample_id'):
                zone['farm_sample_id'] = linked['farm_sample_id']
                zone['farm_training_hit_at'] = linked.get('farm_training_hit_at', linked.get('hit_at'))
            if linked:
                zone['farm_route_key'] = linked.get('farm_route_key', id(linked))
                for field in ('farm_target_id', 'farm_target_relation', 'farm_target_position'):
                    if field in linked:
                        zone[field] = linked[field]
            if matched and not zone.get('warning'):
                # 出招和命中特效属于同一技能，不能重新计时并多躲数秒。
                zone['farm_expires_at'] = float(matched['hit_at']) + 0.5
                if matched.get('aimed_geometry'):
                    aimed.inherit_effect(zone, matched, source_position)
                    zone['farm_unknown_direction'] = matched.get('farm_unknown_direction', False)
                    if matched.get('farm_unknown_direction'):
                        zone['radius'] = matched['radius']
                        if 'farm_base_radius' in matched:
                            zone['farm_base_radius'] = matched['farm_base_radius']
                if matched.get('farm_target_unknown'):
                    zone.update(center=None, player_center=None, targeted=False, source_position=None)
                elif matched.get('targeted') and matched.get('player_center'):
                    zone.update(center=matched['player_center'], player_center=matched['player_center'], targeted=True)
                if matched.get('boss_anchored'):
                    use_effect = effect_position is not None and not (
                        skill_id in BOSS_LARGE_CIRCLES and matched.get('farm_center_source') == 'model')
                    anchor = effect_position if use_effect else matched['center']
                    if effect_position and matched.get('farm_base_radius') is not None:
                        zone['radius'] = matched['farm_base_radius']
                    zone.update(center=anchor, source_position=anchor,
                                player_center=None, targeted=False, boss_anchored=True, retain_outside=True,
                                farm_center_source='effect' if use_effect else matched.get('farm_center_source'))
            elif not zone.get('warning') and zone.get('targeted') and not matched and skill_id not in BOSS_CENTERED_CIRCLES and zone.get('shape') not in ('rect', 'fan'):
                # 仅有特效时等待实际坐标，不把当前玩家位置当作落点。
                zone.update(center=None, player_center=None, targeted=False, source_position=None)
            elif skill_id in BOSS_CENTERED_CIRCLES:
                origin, _ = self._caster_pose_reader.read(self._pm, self._bridge, source_address, source_position, now)
                anchor = aimed.world_point(origin) or effect_position or aimed.world_point(source_position)
                zone.update(center=anchor, source_position=anchor, player_center=None,
                            targeted=False, boss_anchored=True, retain_outside=True,
                            farm_center_source='model' if origin else 'effect' if effect_position else 'unit_fallback')
            elif zone.get('shape') in ('rect', 'fan') and not zone.get('warning'):
                # 只观测到特效时，仍从施法者出发，不把当前位置当矩形中心。
                origin, facing = self._caster_pose_reader.read(self._pm, self._bridge, source_address, source_position, now)
                self._farm_direction(zone, {}, origin, facing, source_position)
            self._log_zone_recognition(zone, player, '特效')
            self._training_register(zone, player, now, effect=dict(effect))
            if self._capture:
                self._capture({'kind': 'recognized_effect', 'effect': effect,
                               'source_position': source_position, 'source_address': source_address}, player)

    def _dodge(self, pm: Any, bridge: Any, player: Any, now: float,
               scene_address: int = 0, hero: int = 0) -> dict:
        if not self._actions_allowed():
            return {'handled': False}
        if not self.read_only and self._roll.observe(pm, scene_address, hero, player, now):
            # 翻滚动作期间不续发牵引、不清攻击动作，也不因瞬间出圈抢回普攻。
            self._training_observe(player, now)
            return {'handled': True, 'reason': 'roll_pending'}
        for key, zone in list(self._zones.items()):
            deadline = zone.get('farm_expires_at')
            if deadline is not None and now > float(deadline):
                self._zones.pop(key, None)
        was_evading = self._walk_owner is not None
        result = super()._dodge(pm, bridge, player, now, scene_address, hero)
        self._training_observe(self._player or player, now)
        if was_evading and not result.get('handled'):
            self.last_escape_completed = now
            self._log('当前无有效技能范围覆盖，结束躲避并交回战斗')
        if not result.get('handled'):
            # 没有范围覆盖角色时，不因附近的读条或已出圈的技能压住攻击。
            self._casting_until = 0.0
            self.casting = False
        return result

    def _route_segment_allowed(self, a: tuple, b: tuple, covering: list) -> bool:
        # 避免从角色当前位置经过 Boss；不能用这个方向只是“也能出脚下圈”
        # 就把角色送到施法者面前。各路段都必须至少不靠近附近 Boss。
        centers = list(self._boss_positions)
        # 挂机快照的 Boss 列表可能为空或已滞后；正在躲避的技能仍有
        # 已缓存的施法者中心。未知方向时按圆形保守处理，不能重规划
        # 成一条先绕回施法者附近的路线。
        for item in covering:
            zone = item[2]
            if zone.get('aimed_geometry') or zone.get('farm_unknown_direction') or zone.get('boss_anchored'):
                center = zone.get('_center') or zone.get('farm_origin') or zone.get('source_position')
                if aimed.world_point(center):
                    centers.append(center)
        for pos in centers:
            if not aimed.world_point(pos):
                continue
            boss = (float(pos[0]), float(pos[2]))
            dx, dz = b[0] - a[0], b[1] - a[1]
            length2 = dx * dx + dz * dz
            t = max(0.0, min(1.0, ((boss[0] - a[0]) * dx + (boss[1] - a[1]) * dz) / length2)) if length2 else 0.0
            closest = (a[0] + t * dx, a[1] + t * dz)
            if math.dist(a, boss) <= 20 and math.dist(closest, boss) < math.dist(a, boss) - 0.15:
                return False
        return True

    def _route_corner_reach(self) -> float:
        return WALK_STOP_RESERVE

    def _route_corner_join_allowed(self, start: tuple, target: tuple, now: float) -> bool:
        # 提前衔接只允许当前脚下到下一点确实有直达路径，不能切过墙角。
        key = (self._scene, start, target)
        cached = self._corner_join_cache
        if cached and cached[0] == key and now - cached[1] < 0.25:
            return cached[2]
        allowed = False
        if self._pm and self._bridge and self._scene and self._hero:
            try:
                from tools.live_pathing import find_path
                data = find_path(self._pm, self._bridge, self._scene, self._hero,
                                 start, target, timeout=0.2)
                route = read_route(data, start, target)
                allowed = bool(route and math.dist(route[-1], target) <= 0.3
                               and all(distance_to_leg(point, start, target) <= 0.15 for point in route))
            except Exception:  # 未经客户端验证不能抄近路。
                pass
        self._corner_join_cache = (key, now, allowed)
        return allowed

    def _route_endpoint_safe(self, player: Any, center: Any, zone: dict) -> bool:
        planned = {**zone, 'walk_issued': True,
                   'exit_margin': float(zone.get('exit_margin', EXIT_MARGIN)) + WALK_STOP_RESERVE}
        return super()._route_endpoint_safe(player, center, planned)

    @staticmethod
    def _priority_rectangle(covering: list) -> dict | None:
        return next((zone for _, _, zone, *_ in sorted(covering, key=lambda item: item[0])
                     if zone.get('shape') == 'rect' and zone.get('aimed_geometry')
                     and zone.get('axis') and zone.get('_center')), None)

    @staticmethod
    def _rectangle_exit_face(path: tuple, zone: dict) -> str | None:
        """First boundary crossed by the verified path, even if it bends later."""
        ax, az = zone['axis']
        cx, _, cz = zone['_center']
        margin = float(zone.get('exit_margin', EXIT_MARGIN))
        length = float(zone['length'])
        half_width = float(zone['width']) / 2

        def project(point):
            dx, dz = point[0] - cx, point[1] - cz
            return (dx * ax + dz * az, -dx * az + dz * ax)

        along, side = project(path[0])
        if not (-margin <= along <= length + margin and abs(side) <= half_width + margin):
            return None
        for point in path[1:]:
            next_along, next_side = project(point)
            if next_along < -margin:
                t_end = (-margin - along) / (next_along - along)
            elif next_along > length + margin:
                t_end = (length + margin - along) / (next_along - along)
            else:
                t_end = math.inf
            side_limit = math.copysign(half_width + margin, next_side)
            t_side = ((side_limit - side) / (next_side - side)
                      if abs(next_side) > half_width + margin else math.inf)
            if math.isfinite(min(t_end, t_side)):
                return 'side' if t_side <= t_end else 'end'
            along, side = next_along, next_side
        return None

    def _direct_escape_target(self, player: Any, covering: list) -> None:
        # 挂机下发和翻滚都依赖本次验证的 ArenaWalk，不能绕过规划器。
        return None

    def _plan_arena_escape(self, player: Any, covering: list, now: float) -> Any:
        context = (self._scene, tuple(sorted(z.get('farm_route_key', id(z)) for _, _, z, *_ in covering)))
        if context != self._route_probe_context:
            self._route_probe_context = context
            self._route_probe_offset = 0
            self._route_attempt_at = float('-inf')
            self._roll.aim = None
            self._arena_walk = None
        self._roll_covering = covering
        previous = self._arena_walk
        rectangle = self._priority_rectangle(covering)
        plan = self._find_farm_escape(player, covering, now, rectangle)
        face = self._rectangle_exit_face(plan.escape.path, rectangle) if plan and rectangle else None
        if plan is not previous and face:
            label = '横向出框' if face == 'side' else '纵向出框（未找到可用侧路）'
            self._log(f"{rectangle.get('label', '矩形技能')}({rectangle.get('skill_id')}) "
                      f"选路：{label}，预计 {plan.escape.length:.2f}m")
        for _, _, zone, _, _, _ in covering:
            sample = self._training_samples.get(zone.get('farm_sample_id'))
            if sample is None:
                continue
            signature = tuple(plan.escape.path) if plan else None
            if sample.get('plan_logged') and sample.get('plan_signature') == signature:
                continue
            sample.update(plan_logged=True, plan_signature=signature)
            self._training_emit(sample, 'route', player, now, verified=plan is not None,
                                path=signature, length=plan.escape.length if plan else None,
                                rectangle_exit_face=face if zone is rectangle else None,
                                decision='evade' if plan else 'no_verified_path',
                                overlapping_samples=[item[2].get('farm_sample_id') for item in covering])
        return plan

    def _halt_attack(self, pm: Any, bridge: Any, zone: dict, scene_address: int = 0) -> None:
        # H 对应客户端处理器，失败时不继续走位；下次扫描仍会重试停攻。
        with self.move_lock:
            if not self._actions_allowed():
                return
            bridge.pause_auto_attack(scene_address=scene_address, timeout=0.2)
            zone['halted'] = True
        self._log('已执行 H 暂停自动攻击，准备躲避')

    def _update_walk(self, pm: Any, bridge: Any, zone: dict, target: Any,
                     player: Any, now: float, scene_address: int, hero: int,
                     distance: float | None) -> None:
        moment = time.monotonic() if self._enabled else now
        if self._roll.try_roll(pm, bridge, self._manager, player,
                               self._roll_covering, self._arena_walk, moment):
            return
        aim = self._roll.aim
        rectangle = self._priority_rectangle(self._roll_covering) if aim else None
        walking_side = (rectangle and self._arena_walk
                        and self._rectangle_exit_face(self._arena_walk.escape.path, rectangle) == 'side')
        if aim is not None and not walking_side:
            # 转向也只沿刚核实的直达出口走，不强改朝向或跳过墙角。
            from tools.skill_dodge import ArenaWalk
            from tools.dodge_routes import Escape
            landing = aim['landing']
            path = ((player[0], player[2]), (landing[0], landing[2]))
            self._arena_walk = ArenaWalk(Escape(path, math.dist(*path), 0), path[0], moment)
            zone['arena_planned'] = True
            target = landing
        if self._arena_walk is not None:
            super()._update_walk(pm, bridge, zone, target, player, moment, scene_address, hero, distance)

    def _find_farm_escape(self, player: Any, covering: list, now: float, rectangle: dict | None) -> Any:
        def is_side(path):
            return self._rectangle_exit_face(path, rectangle) == 'side'

        def is_near_side(walk):
            if not is_side(walk.escape.path):
                return False
            ax, az = rectangle['axis']
            cx, _, cz = rectangle['_center']
            lateral = -(player[0] - cx) * az + (player[2] - cz) * ax
            direct = (float(rectangle['width']) / 2 + float(rectangle.get('exit_margin', EXIT_MARGIN))
                      + WALK_STOP_RESERVE - abs(lateral))
            # Allow the sampled end point and a small bend, but recheck a
            # cached route that heads down the length before turning sideways.
            return walk.escape.length <= direct + 0.7

        # 单圈优先探最近的径向出口；只有明显绕远的缓存路线才需要再探路。
        circle = covering[0][2] if len(covering) == 1 and covering[0][2].get('shape') == 'circle' else None
        radial = None
        shortest = math.inf
        if circle and circle.get('_center') is not None:
            radial = aimed.axis_toward(circle['_center'], player)
            radius = float(circle['radius']) + float(circle.get('exit_margin', EXIT_MARGIN)) + WALK_STOP_RESERVE
            shortest = radius - math.dist((player[0], player[2]), (circle['_center'][0], circle['_center'][2]))

        def short_exit(walk):
            if rectangle:
                return is_near_side(walk)
            return not radial or walk.escape.length <= shortest + 0.45

        prefer_path = is_side if rectangle else None
        previous = self._arena_walk
        fallback = super()._plan_arena_escape(player, covering, now, prefer_path=prefer_path)
        if fallback is not None and (fallback is previous or short_exit(fallback)):
            return fallback
        if now - self._route_attempt_at < 0.4:
            return fallback
        self._route_attempt_at = now
        if not (self._pm and self._bridge and self._scene and self._hero):
            return fallback
        from tools.live_pathing import find_path
        start = (float(player[0]), float(player[2]))
        zones = [(zone['_center'], {**zone, 'walk_issued': True,
                  'exit_margin': float(zone.get('exit_margin', EXIT_MARGIN)) + WALK_STOP_RESERVE})
                 for _, _, zone, _, _, _ in covering if zone.get('_center') is not None]

        # 基类圆形射线固定加 MARGIN，补齐更大的退出和收步余量。
        for _, zone in zones:
            if zone.get('shape') == 'circle':
                zone['radius'] += max(0.0, zone['exit_margin'] - MARGIN)

        def goals(directions, reserve):
            options = []
            for direction in directions:
                need = max((self._exit_distance(player, direction, center, zone)
                            for center, zone in zones), default=0.0)
                if not math.isfinite(need) or not 0.1 < need <= 30:
                    continue
                distance = need + reserve
                goal = (start[0] + direction[0] * distance, start[1] + direction[1] * distance)
                if self._route_segment_allowed(start, goal, covering):
                    options.append((distance, goal))
            return [goal for _, goal in sorted(options)]

        # Even with a cached end exit, verify the nearer lateral exits first.
        # Try two depths in case the client snaps the path back inside the box.
        candidates = []
        if rectangle:
            x, z = rectangle['axis']
            for reserve in RECT_PROBE_RESERVES:
                candidates.extend(goals(((-z, x), (z, -x)), reserve))
        if fallback is None or radial:
            # 以最近出口为零度，两侧按相同角度展开，避免四次探路中两次撞同一堵墙。
            base = math.atan2(radial[1], radial[0]) if radial else 0.0
            directions = [(math.cos(base + i * math.pi / 8), math.sin(base + i * math.pi / 8)) for i in range(16)]
            candidates.extend(goals(directions, 0.3))
        candidates = list(dict.fromkeys(candidates))
        start_index = self._route_probe_offset % len(candidates) if candidates else 0
        self._route_probe_offset = start_index + 4
        attempts = (candidates[start_index:] + candidates[:start_index])[:4]
        missing = rejected = errors = 0
        last_error = ''
        for goal in attempts:
            try:
                data = find_path(self._pm, self._bridge, self._scene, self._hero, start, goal, timeout=0.2)
                route = read_route(data, start, goal)
            except Exception as exc:  # noqa: BLE001 — 未验证的路不能下发。
                errors += 1
                last_error = str(exc)
                continue
            if not route:
                missing += 1
                continue
            self._arena.remember(route)
            # Re-rank with the new route without treating the unissued fallback
            # as an in-progress walk that should be kept for stability.
            self._arena_walk = None
            plan = super()._plan_arena_escape(player, covering, now, prefer_path=prefer_path)
            if plan is not None:
                if short_exit(plan):
                    return plan
                fallback = plan
            rejected += 1
        if fallback is not None:
            self._arena_walk = fallback
            return fallback
        self._arena_fallback_logged = True  # 挂机只走已验证路径，不使用基础类的直线兜底。
        note = f'，最近错误：{last_error}' if last_error else ''
        self._log(f'没有找到已验证的安全出口：探路 {len(attempts)} 个，'
                  f'无有效路径 {missing}，路线未通过安全检查 {rejected}，寻路异常 {errors}{note}')
        return None

    def _stop_walk(self, bridge: Any, player: Any, now: float) -> None:
        if self._walk_owner is not None and self._walk_owner.get('walk_issued'):
            super()._stop_walk(bridge, player, now)

    def _issue_move(self, pm: Any, bridge: Any, manager: int, target: tuple,
                    before: tuple, attempt: int, scene_address: int, hero: int) -> Any:
        # 只走规划器已经验证过的路段，不能退回直线穿墙。
        if self._arena_walk is None or self.read_only:
            raise RuntimeError('没有经过寻路验证的安全路径')
        from tools.live_pathing import move_command_accepted

        sample = self._training_samples.get((self._walk_owner or {}).get('farm_sample_id'))
        try:
            if not self._actions_allowed():
                raise RuntimeError('挂机躲避已停止')
            result = bridge.hero_start_move_by_point(manager_address=int(manager), target=target)
            if not move_command_accepted(result):
                if sample:
                    self._training_emit(sample, 'move_rejected', before, time.monotonic(),
                                        target=target, result=result)
                if math.hypot(target[0] - before[0], target[2] - before[2]) <= self._route_corner_reach():
                    # 客户端可能把很近的拐点当作已到达，下一帧交接后续路段，
                    # 不能为此强制恢复移动或越过未经验证的墙角。
                    raise RuntimeError('躲避拐点已在到点范围内，检查后续路段')
                # 与副本牵引相同：先解除残留的攻击等待、恢复移动态，再立即
                # 补发一次已验证路段。正常行走不碰状态，也不等攻击播完才重试。
                if not self._actions_allowed():
                    raise RuntimeError('挂机躲避已停止')
                state = self._walk_owner if self._walk_owner is not None else {}
                self._break_attack_animation(pm, state)
                if not self._actions_allowed():
                    raise RuntimeError('挂机躲避已停止')
                self._force_move_state(pm, state)
                if not self._actions_allowed():
                    raise RuntimeError('挂机躲避已停止')
                result = bridge.hero_start_move_by_point(manager_address=int(manager), target=target)
                if not move_command_accepted(result):
                    raise RuntimeError('客户端未接受躲避移动，等待下一次检查重试')
        except Exception as exc:
            if sample:
                self._training_emit(sample, 'move_failed', before, time.monotonic(), target=target, error=str(exc))
            raise
        if sample:
            self._training_emit(sample, 'move_issued', before, time.monotonic(),
                                target=target, attempt=attempt, result=result)
        return result
