"""精英躲避的翻滚后备：验证前方整段路线，客户端回执与实际施法分别记录。"""
from __future__ import annotations

import json
import math
import time
from typing import Any

from tools import aimed_skill_geometry as aimed
from tools.dodge_routes import distance_to_leg, read_route
from tools.skill_runtime import BuffReader, SkillStartReader, _read_f32


class FarmRoll:
    # 客户端 EffectConfig 1170050102：向前 50000（5m），持续 500ms。
    DISTANCE = 5.0
    DURATION = 0.5
    # 翻滚还有 800ms 的动作保护；此时不能强制清动作/续发牵引。
    HOLD = 0.85
    CONFIRM_TIMEOUT = 1.1

    def __init__(self, host: Any) -> None:
        self.host = host
        self.key = None
        self.pending: dict | None = None
        self.aim: dict | None = None
        self.retry_after = 0.0
        self._unsupported_logged = False

    def reset(self) -> None:
        self.pending = self.aim = None
        self.key = None
        self.retry_after = 0.0

    def _bind(self, pm: Any, scene: int, hero: int) -> None:
        key = (pm, scene, hero)
        if key != self.key:
            self.reset()
            self.key = key
            self._casts = SkillStartReader(pm)
            self._buffs = BuffReader(pm)

    def observe(self, pm: Any, scene: int, hero: int, player: Any, now: float) -> bool:
        self._bind(pm, scene, hero)
        pending = self.pending
        if pending is None:
            return False
        elapsed = now - pending['at']
        confirmed = bool(pending.get('confirmed'))
        if not confirmed:
            cast = self._casts.read(hero)
            buffs = self._buffs.read(hero)
            skill_id = int((cast or {}).get('skill_id') or 0)
            confirmed = (11700501 <= skill_id <= 11700516 or any(
                int(row.get('config_id') or 0) in pending['buff_ids'] for row in buffs))
            if confirmed:
                pending['confirmed'] = True
                pending['confirmed_at'] = now
                self.host._log('翻来覆去滚：已回读到施法/自身 Buff，等待翻滚完成')
        if confirmed and now - pending.get('confirmed_at', pending['at']) >= self.HOLD:
            progress = math.hypot(player[0] - pending['start'][0], player[2] - pending['start'][2])
            self.host._log(f'翻来覆去滚：动作保护结束，实际位移 {progress:.2f}m，重新检查技能范围')
            self.pending = self.aim = None
            return False
        if not confirmed and elapsed >= self.CONFIRM_TIMEOUT:
            self.host._log('翻来覆去滚：未确认施法成功，恢复走路躲避')
            self.pending = self.aim = None
            return False
        return True

    @staticmethod
    def _remaining(plan: Any, player: Any) -> float:
        if plan is None:
            return math.inf
        path = ((player[0], player[2]), *plan.escape.path[plan.leg:])
        return sum(math.dist(a, b) for a, b in zip(path, path[1:]))

    def _urgent(self, pm: Any, manager: int, player: Any, covering: list,
                plan: Any, now: float) -> str | None:
        if any(not z.get('cast_zone') and not z.get('farm_expires_at') and not z.get('expires_at')
               for _, _, z, *_ in covering):
            return '仅收到落地特效，走路可能来不及'
        speed = _read_f32(pm, manager + 48)
        if speed is not None and math.isfinite(speed) and 0.2 <= speed <= 30:
            deadline = min(item[0] for item in covering)
            if deadline - now <= self._remaining(plan, player) / speed + 0.25:
                return '预计走路无法在命中前出范围'
        owner = self.host._walk_owner or {}
        since = owner.get('walk_progress_at') or owner.get('first_issue_at')
        if since is not None and now - float(since) >= 0.35 and owner.get('walk_stall'):
            return '走位未起步或停住'
        return None

    def _verified_exit(self, pm: Any, bridge: Any, player: Any, covering: list,
                       plan: Any) -> tuple | None:
        from tools.live_pathing import find_path
        host = self.host
        start = (float(player[0]), float(player[2]))
        rectangle = host._priority_rectangle(covering) if any(row[2].get('shape') == 'rect' for row in covering) else None
        prefer_side = (rectangle and plan and host._rectangle_exit_face(plan.escape.path, rectangle) == 'side')
        directions = []
        if plan is not None:
            axis = aimed.axis_toward(player, (plan.target[0], player[1], plan.target[1]))
            if axis:
                directions.append(axis)
        for item in sorted(covering, key=lambda row: row[5]):
            axis = aimed.axis_toward(player, item[3])
            if axis and axis not in directions:
                directions.append(axis)
        # 只校验短方向，不能沿拐弯路线翻滚或穿过墙角。
        for dx, dz in directions[:3]:
            end = (start[0] + dx * self.DISTANCE, start[1] + dz * self.DISTANCE)
            landing = (end[0], player[1], end[1])
            if prefer_side and host._rectangle_exit_face((start, end), rectangle) != 'side':
                continue
            if not host._route_segment_allowed(start, end, covering):
                continue
            if not host._path_avoids_other_warnings(player, (dx, dz), self.DISTANCE + 0.3, covering):
                continue
            zones = [(z, z.get('_center') or z.get('center')) for z in host._zones.values()]
            if any(center is None or not host._route_endpoint_safe(landing, center, z) for z, center in zones):
                continue
            # 朝向允许少量读数误差，连两侧边界也要确认不会撞墙/进入别的预警。
            good = True
            for side in (0.0, -0.55, 0.55):
                goal = (end[0] - dz * side, end[1] + dx * side)
                side_axis = aimed.normalized_axis(goal[0] - start[0], goal[1] - start[1])
                side_landing = (goal[0], player[1], goal[1])
                if ((prefer_side and host._rectangle_exit_face((start, goal), rectangle) != 'side')
                        or not host._route_segment_allowed(start, goal, covering)
                        or not host._path_avoids_other_warnings(player, side_axis, math.dist(start, goal), covering)
                        or any(not host._route_endpoint_safe(side_landing, c, z) for z, c in zones)):
                    good = False
                    break
                try:
                    data = find_path(pm, bridge, host._scene, host._hero, start, goal, timeout=0.12)
                    route = read_route(data, start, goal)
                    if not route or math.dist(route[-1], goal) > 0.3 or any(
                            distance_to_leg(p, start, goal) > 0.12 for p in route):
                        good = False
                        break
                except Exception:
                    good = False
                    break
            if good:
                current = host._refresh_player(pm, bridge)
                if current is None or math.hypot(current[0] - player[0], current[2] - player[2]) > 0.15:
                    # 探路期间角色可能仍在走；旧起点不能授权从新位置前滚。
                    return None
                return (dx, dz), landing
        return None

    def try_roll(self, pm: Any, bridge: Any, manager: int, player: Any,
                 covering: list, plan: Any, now: float, *, urgent_reason: str | None = None) -> bool:
        """True 表示正在等待翻滚；False 继续原有走路，绝不阻塞等待。"""
        host = self.host
        self._bind(pm, host._scene, host._hero)
        if host.read_only or not covering or not host._scene or not host._hero:
            return False
        if now < self.retry_after:
            return False
        if self.aim and (now - self.aim['at'] > 0.7 or
                         math.dist((player[0], player[2]), self.aim['start']) > 0.15):
            # 已走动/过期后必须重新验证完整 5m，不能使用旧落点。
            self.aim = None
        if self.aim is not None and plan is not None:
            rectangle = host._priority_rectangle(covering) if any(row[2].get('shape') == 'rect' for row in covering) else None
            x, _, z = self.aim['landing']
            path = ((player[0], player[2]), (x, z))
            if (rectangle and host._rectangle_exit_face(plan.escape.path, rectangle) == 'side'
                    and host._rectangle_exit_face(path, rectangle) != 'side'):
                self.aim = None
        reason = urgent_reason or self._urgent(pm, manager, player, covering, plan, now)
        if reason is None:
            self.aim = None
            return False
        dispatch_started = False
        skill_id = 0
        try:
            state = json.loads(bridge.dodge_roll(scene_address=host._scene))
            if state.get('ready') is not True:
                self.retry_after = now + min(2.0, max(0.3, float(state.get('cooldown_ms') or 0) / 1000))
                return False
            skill_id = int(state.get('skill_id') or 0)
            if not 11700501 <= skill_id <= 11700516:
                return False
            route = self._verified_exit(pm, bridge, player, covering, plan) if self.aim is None else None
            if self.aim is None:
                if route is None:
                    self.retry_after = now + 0.4
                    return False
                axis, landing = route
                self.aim = {'axis': axis, 'landing': landing,
                            'start': (player[0], player[2]), 'at': now}
            # 基线读掉旧施法消息；之后只有新回执/自身 Buff 才算实际放出了技能。
            self._casts.read(host._hero)
            self._buffs.read(host._hero)
            with host.move_lock:
                if (not host._actions_allowed() or (host._thread is not None and
                        (not host._enabled or host._stop_event is None or host._stop_event.is_set()))):
                    return False
                dispatch_started = True
                response = json.loads(bridge.dodge_roll(scene_address=host._scene,
                    manager_address=manager, direction=self.aim['axis']))
            if response.get('dispatched') is not True:
                # 尚未朝向出口时继续走路；下帧按实际朝向再检查，不盲目翻滚。
                if response.get('aligned') is not False:
                    self.retry_after = now + 0.5
                    self.aim = None
                return False
            own_skill = host.catalog.skill(skill_id)
            issued_at = time.monotonic() if host._enabled else now
            self.pending = {'at': issued_at, 'start': tuple(player), 'confirmed': False,
                            'buff_ids': set(getattr(own_skill, 'self_buffs', ()))}
            self.retry_after = issued_at + self.CONFIRM_TIMEOUT
            host._log(f'{reason}，H 停攻后向已验证出口使用翻来覆去滚（5m），等待客户端确认')
            for item in covering:
                item[2]['walk_issued'] = False
            return True
        except Exception as exc:
            self.retry_after = now + 2.0
            if dispatch_started:
                # 桥接超时可能发生在实际派发之后，不能马上续发牵引打断翻滚。
                own_skill = host.catalog.skill(skill_id)
                self.pending = {'at': time.monotonic() if host._enabled else now,
                                'start': tuple(player), 'confirmed': False,
                                'buff_ids': set(getattr(own_skill, 'self_buffs', ()))}
                host._log(f'翻滚回执不确定，先回读施法状态，暂停续发走路：{exc}')
                return True
            if not self._unsupported_logged:
                self._unsupported_logged = True
                host._log(f'翻滚后备暂不可用，继续走路躲避：{exc}')
            return False
