"""正式副本：复用 dev 技能识别，以共享寻路步行完成躲避。"""
from __future__ import annotations

import math
import time
from typing import Any

from app.core.farm_roll import FarmRoll
from tools.dodge_routes import Escape, distance_to_leg, read_route
from tools.aimed_skill_geometry import resolve_fan_liang_skills, swept_fan_contains, world_point
from tools.skill_dodge import (
    ArenaWalk, BOSS_LARGE_CIRCLES, EXIT_MARGIN, IGNORE_DODGE_SKILLS as SHARED_IGNORE_DODGE_SKILLS,
    INSIDE_TOLERANCE, MARGIN, OBSTACLE_CHECK_SECONDS, OBSTACLE_PROGRESS, SkillDodge, has_horizontal,
)


class DungeonDodge(SkillDodge):
    # 李牧、秦啸天的大圆从 BOSS 身下展开，炸弹使用脚下落点。
    FAN_LIANG_FAN = 521162
    FAN_LIANG_RECT = 521163
    FAN_LIANG_BOMB = 521164
    FAN_LIANG_AIMED_SKILLS = {FAN_LIANG_FAN, FAN_LIANG_RECT}
    FAN_LIANG_SKILLS = FAN_LIANG_AIMED_SKILLS | {FAN_LIANG_BOMB}
    BOSS_ANCHORED_SKILLS = {512132, 690122, FAN_LIANG_RECT} | BOSS_LARGE_CIRCLES
    BOMB_SKILLS = {512133, 690123, FAN_LIANG_BOMB}
    BOMB_PADDING = 0.5
    # 多次在离目标约 0.4~0.5m 处停步。只延长牵引目标，
    # 实际出险仍按原覆盖边界立即停步，避免尾段反复下发不到半米的路点。
    WALK_BRAKE_ALLOWANCE = 0.5
    # 预设点只是同等出口的偏好；炸弹后尽量留出应对下一招的距离。
    POINT_EXIT_EXTRA = 0.15
    GUMU_MAP = 1131
    GUMU_RETURN_THRESHOLD = 5.0
    GUMU_RETURN_STEP = 3.0
    BOMB_CASTER_SPACING = 5.5
    BOMB_LANDING_MARGIN = 0.15
    # 范亮极的单位坐标在两次走近玩家后仍停在台阶上。模型读不到时，
    # 沿初始施法方向检查一段可能的顶点范围，优先从侧边短闪。
    FAN_LIANG_UNKNOWN_ORIGIN_ADVANCE = 3.0
    # 单位坐标和朝向都是估计值时，扇形边缘需要额外留出误差。
    FAN_LIANG_FAN_FALLBACK_MARGIN = 0.6
    # 16:44:35 距顶点 4.08m、偏轴 33.5° 仍掉血 16161。表中 45° 的
    # 含义未完全确认；古墓规划暂按每侧 45° 防守，保留原始角度供复盘。
    FAN_LIANG_GUARD_HALF_ANGLE = math.radians(45.0)
    # 仅有单位坐标时，施法方向和模型位置可能滞后；两侧各预留经验余量。
    FAN_LIANG_RECT_SIDE_UNCERTAINTY = 0.8
    # 正常从 UTransformComponent 冻结 BOSS 施法位置：6m 技能半径，
    # 加 0.5m 安全余量和 0.5m 边界余量，按距圈心 7m 出圈。
    # 下面的应急距离仅用于实时模型和特效圈心均不可读的情况。
    # 单位坐标可能停在出生点：旧记录“距 BOSS 17m”实际仍在模型身边。
    # 00:30 旧坐标 17m 的首次落点距真实圈心仅 5.88m；特效补跳后短走
    # active=0，尚未同步真身便掉血 3479。首次躲避也要覆盖圈心误差。
    # 20.5m 仅覆盖圈心未知时的估计误差，绝不替代已取得的 BOSS 实际施法圈心。
    LIMU_LARGE_CIRCLE_SAFE_DISTANCE = 20.5
    LIMU_LARGE_CIRCLE_MARGIN = 0.5
    LIMU_LARGE_CIRCLE_CENTER_PADDING = 0.5
    # 512132 配置长 8m，实战沿轴 12.14m 正中仍被命中掉 3249 血：按 13m 建模。
    LIMU_RECT_SKILL = 512132
    LIMU_RECT_MIN_LENGTH = 13.0
    LIMU_SKILLS = {512132, 512133, 512134}
    # 狂暴是不可规避的全屏/溅射状态，不应打断攻击或触发走位。
    IGNORE_DODGE_SKILLS = SHARED_IGNORE_DODGE_SKILLS
    # 单位坐标兜底时，沿出圈方向扫描扇形前移窗口的最大距离（米）。
    FAN_SCAN_DISTANCE = 10.0

    # 副本里同一套圆形特效可能被多个技能复用，复盘时只打印 shape 和
    # 技能 ID 不够直观。类别由技能 ID 优先决定，未知技能再按几何属性兜底。
    SKILL_CATEGORIES = {
        512132: "Boss来源矩形（技能1）",
        512133: "玩家脚下炸弹圆圈（技能2）",
        512134: "Boss身下大圆圈（技能3）",
        690122: "Boss来源矩形（技能1）",
        690123: "玩家脚下炸弹圆圈（技能2）",
        690124: "Boss身下大圆圈（技能3）",
        FAN_LIANG_FAN: "Boss来源扇形",
        FAN_LIANG_RECT: "Boss来源矩形",
        FAN_LIANG_BOMB: "玩家脚下炸弹圆圈",
    }

    def __init__(self, catalog: Any, run: Any, host: Any) -> None:
        self.run = run
        self.host = host
        # 游戏改号（52116x → 51313x）后按技能表描述定位范亮极，不再写死编号。
        cls = type(self)
        resolved = resolve_fan_liang_skills(catalog)
        self.FAN_LIANG_FAN = int(resolved.get("fan") or 0)
        self.FAN_LIANG_RECT = int(resolved.get("rect") or 0)
        self.FAN_LIANG_BOMB = int(resolved.get("bomb") or 0)
        self.FAN_LIANG_AIMED_SKILLS = {self.FAN_LIANG_FAN, self.FAN_LIANG_RECT}
        self.FAN_LIANG_SKILLS = self.FAN_LIANG_AIMED_SKILLS | {self.FAN_LIANG_BOMB}
        self.BOSS_ANCHORED_SKILLS = {512132, 690122, self.FAN_LIANG_RECT} | BOSS_LARGE_CIRCLES
        self.BOMB_SKILLS = {512133, 690123, self.FAN_LIANG_BOMB}
        categories = dict(cls.SKILL_CATEGORIES)
        for legacy in (cls.FAN_LIANG_FAN, cls.FAN_LIANG_RECT, cls.FAN_LIANG_BOMB):
            categories.pop(legacy, None)
        for skill_id, label in (
            (self.FAN_LIANG_FAN, "Boss来源扇形"),
            (self.FAN_LIANG_RECT, "Boss来源矩形"),
            (self.FAN_LIANG_BOMB, "玩家脚下炸弹圆圈"),
        ):
            if skill_id > 0:
                categories[skill_id] = label
        self.SKILL_CATEGORIES = categories
        self._roll = FarmRoll(self)
        super().__init__(catalog, lambda message: host._log("副本躲避", message),
                         path_move=self._path_move_hook)

    def reset(self) -> None:
        super().reset()
        self._roll.reset()
        self._return_window: tuple[float, float] | None = None
        self._return_leg: tuple[float, float, tuple] | None = None

    def _dodge(self, pm: Any, bridge: Any, player: Any, now: float,
               scene_address: int = 0, hero: int = 0) -> dict:
        pending = self._roll.pending
        if not self.read_only and pending and self._roll.observe(pm, scene_address, hero, player, now):
            return {"handled": True, "reason": "roll_pending", "skill_id": self.FAN_LIANG_FAN}
        # 新预警即使暂未覆盖脚下，也不能让上一段回点把人带进去。
        if not self.read_only and self._return_leg and self._zones:
            self._stop_return(scene_address)
        owner = self._walk_owner
        result = super()._dodge(pm, bridge, player, now, scene_address, hero)
        if result.get("handled"):
            self._return_window = None
            return result
        self._roll.aim = None
        if (not self.read_only and getattr(self.host, "_map_id", None) == self.GUMU_MAP
                and getattr(self.run, "active", False) and getattr(self.run, "stage", None) == "clearing"
                and self.run.boss_fight and scene_address and hero and self._manager):
            current = getattr(self.host, "_position", None) or player
            if (owner and owner.get("skill_id") in self.FAN_LIANG_SKILLS
                    and (owner.get("first_progress_logged") or (pending and pending.get("confirmed"))
                         or (owner.get("walk_from") and self.distance(current, owner["walk_from"]) > 0.4))):
                # 警示特效可能提前回收，至少等到预计命中后再考虑向内走。
                ready = max(now, float(owner.get("hit_at") or now) + 0.3)
                self._return_window = (ready, now + 2.5)
            if (self._return_window or self._return_leg) and self._return_to_point(
                    pm, bridge, current, now, scene_address, hero):
                return {"handled": True, "reason": "gumu_return"}
        else:
            self._return_window = self._return_leg = None
        return result

    def _stop_return(self, scene: int) -> None:
        self._return_leg = None
        self.host._stop_dungeon_travel(scene)

    def _return_to_point(self, pm: Any, bridge: Any, player: Any, now: float,
                         scene: int, hero: int) -> bool:
        """古墓仅在一次真实躲避后往预设点收一步；等待期间照常攻击。"""
        from tools.live_pathing import find_path, move_command_accepted
        if not self.run.bosses.intersection(self._boss_configs.values()):
            self._return_window = None
            if self._return_leg:
                self._stop_return(scene)
            return False
        if self._return_leg:
            started, length, target = self._return_leg
            left = self.distance(player, target)
            if left <= 0.6 or now - started >= 1.25 or (now - started >= 0.5 and left >= length - 0.2):
                self._stop_return(scene)
                return False
            return True
        ready, until = self._return_window
        if now > until:
            self._return_window = None
            return False
        if self._zones or now < ready:
            return False
        self._return_window = None
        anchor = world_point(self.run.point.get("position"))
        if not anchor or self.distance(player, anchor) <= self.GUMU_RETURN_THRESHOLD:
            return False
        if self.host._dungeon_nav_blocked():
            return False
        gap = self.distance(player, anchor)
        length = min(self.GUMU_RETURN_STEP, gap - 3.5)
        start = (player[0], player[2])
        goal = tuple(player[i] + (anchor[i] - player[i]) * length / gap for i in (0, 2))
        target = (goal[0], player[1], goal[1])
        try:
            data = find_path(pm, bridge, scene, hero, start, goal, timeout=0.12)
            route = read_route(data, start, goal)
            if (not route or math.dist(route[-1], goal) > 0.3
                    or any(distance_to_leg(pt, start, goal) > 0.25 for pt in route)):
                self._log("古墓回点需要绕障，留在安全位置攻击")
                return False
            with self.move_lock:
                if not self.run.active or self._zones or not self._actions_allowed():
                    return False
                bridge.pause_auto_attack(scene_address=scene)
                response = bridge.hero_start_move_by_point(manager_address=self._manager, target=target)
            if not move_command_accepted(response):
                return False
        except Exception as exc:
            self._log(f"古墓回点未确认，继续攻击：{exc}")
            return False
        self._return_leg = (now, length, target)
        self.host._dungeon_nav_touch()
        self._log(f"古墓出险后向预设点回走 {length:.2f}m，距点 {gap:.2f}→{gap-length:.2f}m")
        return True

    def _update_walk(self, pm: Any, bridge: Any, zone: dict, target: Any, player: Any,
                     now: float, scene_address: int, hero: int, distance: float | None) -> None:
        # 只有单个已定向的古墓扇形使用翻滚后备。重叠预警仍交给联合寻路。
        if (zone.get("skill_id") == self.FAN_LIANG_FAN and self._verified_fan(zone)
                and len(self._zones) == 1 and target and self._manager and self._scene and self._hero
                and not self.read_only and not zone.get("arena_planned") and getattr(self.run, "active", False)):
            start, end = (player[0], player[2]), (target[0], target[2])
            length = math.dist(start, end)
            deadline = float(zone["hit_at"])
            # 只剩收步距离时不为补一小步翻滚 5m。未起步还要算上停攻、转向的时间。
            speed = float(getattr(self.host, "_speed", None) or 0)
            reserve = 0.25 if zone.get("first_progress_logged") else 0.55
            remaining = deadline - now
            if (length > 1.5 and remaining > 0
                    and (not speed or remaining <= length / speed + reserve or zone.get("walk_stall"))
                    and not self.host._dungeon_nav_blocked()):
                plan = ArenaWalk(Escape((start, end), length, 0), start, now)
                covering = [(deadline, next(iter(self._zones)), zone, target, distance, length)]
                reason = "预计步行来不及退出扇形" if speed > 0 and remaining <= length / speed + reserve else None
                # 每次以当前选中的出口重新校验，禁止沿用换向前的落点。
                self._roll.aim = None
                if self._roll.try_roll(pm, bridge, self._manager, player, covering, plan, now,
                                       urgent_reason=reason):
                    return
        super()._update_walk(pm, bridge, zone, target, player, now, scene_address, hero, distance)

    def _path_move_hook(self, pm: Any, bridge: Any, before: Any, target_xz: Any,
                        scene_address: int, hero: int) -> Any:
        # 已验过的短横移直接使用精确出口，不再跑第二次 A* 把终点吸附回框内。
        goal = (self._walk_owner or {}).get("rect_leg")
        if goal and len(self._zones) == 1 and math.dist(goal, target_xz) < 0.01 and self._manager:
            if self.host._dungeon_nav_blocked():
                return {"moved": False, "reason": "nav-blocked"}
            target = (goal[0], before[1], goal[1])
            response = bridge.hero_start_move_by_point(manager_address=self._manager, target=target)
            self.host._dungeon_nav_touch()
            return response
        return self.host._dungeon_dodge_step(
            pm, bridge, before, target_xz, scene_address, hero
        )

    @classmethod
    def skill_category(cls, zone: dict[str, Any], categories: dict[int, str] | None = None) -> str:
        """返回日志和截图共用的可读技能类别。"""
        skill_id = int(zone.get("skill_id") or 0)
        known = (categories if categories is not None else cls.SKILL_CATEGORIES).get(skill_id)
        if known:
            return known
        if zone.get("ground_bomb") or zone.get("targeted"):
            return "玩家目标圆圈"
        shape = str(zone.get("shape") or "").lower()
        if shape == "rect":
            return "矩形范围"
        if shape == "fan":
            return "扇形范围"
        if shape == "circle":
            return "圆形范围"
        return "未知范围"

    def _with_skill_category(self, zone: dict[str, Any]) -> dict[str, Any]:
        # 使用实例映射：改号后旧编号可能已属于其它 BOSS，不能再沿用旧类别。
        zone["skill_category"] = self.skill_category(zone, self.SKILL_CATEGORIES)
        return zone

    def _log_skill_category(self, zone: dict[str, Any], *, source: str) -> None:
        self._with_skill_category(zone)
        if zone.get("skill_category_logged") == zone["skill_category"]:
            return
        zone["skill_category_logged"] = zone["skill_category"]
        from tools.skill_recognition_log import skill_recognition
        self.host._log(
            "副本躲避",
            skill_recognition(zone, source),
        )

    def _register(self, effect: dict, source_position: Any, now: float, player: Any = None,
                  *, source_address: int = 0) -> None:
        # 技能特效的 attack 变体可直接对应狂化技能；先丢弃，避免
        # 家族兜底把不可躲的溅射误认成技能 3 圆圈。
        try:
            hint = self._effect_hint(str(effect.get("path") or ""), source_address)
            exact_id = int(hint.get("exact_skill_id") or 0)
        except Exception:
            exact_id = 0
            hint = {}
        if exact_id in self.IGNORE_DODGE_SKILLS:
            self._log(f"忽略不可躲特效：系统编号={exact_id}，狂化/溅射不触发走位")
            return
        address = int(effect.get("effect") or 0)
        if not address or address in self._zones:
            return
        # 基类注册特效时会移除读条圈，先保存当时的锚点和方向。
        casts = [z for z in self._zones.values() if z.get("cast_zone")
                 and (not source_address or z.get("source_address") in (0, None, source_address))
                 and now <= float(z.get("hit_at") or 0) + 0.5]
        bombs = [(key, z) for key, z in self._zones.items() if z.get("cast_zone") and z.get("ground_bomb")
                 and now <= float(z.get("hit_at") or 0) + 0.5]
        super()._register(effect, source_position, now, player, source_address=source_address)
        zone = self._zones.get(address)
        if zone is None:
            return
        self._with_skill_category(zone)
        skill_id = int(zone.get("skill_id") or 0)
        self._pad_limu_rect_length(zone)
        if zone.get("warning") and len(bombs) > 1:
            # 无法唯一关联时保留所有读条圈，不能让通用预警合并掉它们。
            self._zones.update(bombs)
        if zone.get("warning") and len(bombs) == 1:
            bomb_key, bomb = bombs[0]
            anchor = bomb.get("player_center") or bomb.get("center")
            world = self._world_point(effect.get("center"))
            effect_center = world or zone.get("player_center")
            if (bomb.get("skill_id") in self.BOMB_SKILLS and anchor is not None
                    and effect_center is not None
                    and self.distance(anchor, effect_center) <= 1.0):
                # 无技能编号的地面红圈接管了这枚炸弹，保留出圈判定的半径和留量。
                zone.update(skill_id=bomb["skill_id"], ground_bomb=True,
                            radius=max(float(zone["radius"]), float(bomb["radius"])))
                skill_id = bomb["skill_id"]
                zone["bomb_caster_position"] = bomb.get("bomb_caster_position")
                zone["point_exit_dir"] = bomb.get("point_exit_dir")
            else:
                # 不相关的预警不能让基类丢掉仍在生效的原炸弹。
                self._zones[bomb_key] = bomb
        matched_casts = [z for z in casts if z.get("skill_id") == skill_id]
        cast = matched_casts[0] if len(matched_casts) == 1 else None
        if cast is not None and cast.get("point_exit_dir"):
            zone["point_exit_dir"] = cast["point_exit_dir"]
        if skill_id in self.FAN_LIANG_AIMED_SKILLS:
            if cast is not None:
                for key in ("cast_origin_source", "fan_forward_uncertainty", "rect_forward_uncertainty"):
                    if key in cast:
                        zone[key] = cast[key]
                source_position = cast.get("source_position") or source_position
                zone["source_position"] = source_position
            # 模型可读时保持施法原点，否则接受特效自己的世界坐标来校正。
            zone["prefer_effect_center"] = zone.get("cast_origin_source") != "BOSS 模型施法位置"
            zone["targeted"] = False
            zone["player_center"] = None
            zone["center"] = source_position
            if skill_id == self.FAN_LIANG_RECT:
                zone["stop_on_effect_gone"] = True
                zone["axis"] = None
                zone["rect_uncertain_axis"] = True
            elif cast is None:
                zone["fan_forward_uncertainty"] = self.FAN_LIANG_UNKNOWN_ORIGIN_ADVANCE
            else:
                # 同一扇形：判定用 verified_fan_axis，出口候选用 axis。不能在
                # 特效接管时只保留前者，否则会从侧移突然改成沿半径直走。
                zone["axis"] = cast.get("verified_fan_axis")
                zone["walk_issued"] = bool(cast.get("walk_issued"))
                zone["hit_at"] = min(zone["hit_at"], cast["hit_at"])
                zone["expires_at"] = zone["hit_at"] + 0.5
        if int(zone.get("skill_id") or 0) in self.BOSS_ANCHORED_SKILLS:
            zone["boss_anchored"] = True
            zone["targeted"] = False
            zone["player_center"] = None
            zone["center"] = source_position
        if self._is_boss_large_circle(zone):
            if cast is not None:
                for key in ("cast_origin_source", "cast_unit_position", "large_circle_center_verified"):
                    if key in cast:
                        zone[key] = cast[key]
                zone["source_position"] = zone["center"] = cast.get("center") or source_position
                # 同一次技能的特效不能把剩余读条重新计为完整 4.2 秒。
                zone["hit_at"] = min(zone["hit_at"], cast["hit_at"])
            anchor = self._effect_anchor(zone, effect)
            if anchor is not None:
                zone["center"] = anchor[0]
            # 大圈是 Boss 身下的圆形区域：径向走到最近边界即可，
            # 不再交给竞技场路线选择远端出口；特效回收即代表伤害结束。
            zone["prefer_direct_escape"] = True
            zone["stop_on_effect_gone"] = True
        zone["retain_outside"] = True
        if cast is not None and cast.get("verified_fan_axis") and zone.get("shape") == "fan":
            zone["verified_fan_axis"] = cast["verified_fan_axis"]
            zone["verified_fan_half_angle_deg"] = cast["verified_fan_half_angle_deg"]
        if (zone.get("shape") == "fan" and not zone.get("verified_fan_axis")
                and zone.get("targeted") and player is not None):
            # 目标类扇形朝玩家展开：用「施法者 → 玩家」作为中轴，
            # 侧面出圈比整圆径向短得多；方向仍以技能消息为准。
            center = zone.get("center") or zone.get("source_position")
            half = self._fan_half_angle(zone)
            if center and half is not None:
                vx = float(player[0]) - float(center[0])
                vz = float(player[2]) - float(center[2])
                length = math.hypot(vx, vz)
                if length > 0.5:
                    zone["verified_fan_axis"] = (vx / length, vz / length)
                    zone["verified_fan_half_angle_deg"] = half
        if zone.get("shape") != "rect":
            self._log_skill_category(zone, source="特效")
            return
        if cast is not None:
            if skill_id == self.FAN_LIANG_RECT:
                for key in ("rect_escape_side", "rect_leg", "rect_probe_done", "rect_progress"):
                    if key in cast:
                        zone[key] = cast[key]
            if skill_id in (self.LIMU_RECT_SKILL, self.FAN_LIANG_RECT):
                # 读条转特效前后仍是同一击，不能重启计时或丢失出圈余量。
                zone["hit_at"] = min(zone["hit_at"], cast["hit_at"])
                zone["expires_at"] = zone["hit_at"] + 0.5
                zone["walk_issued"] = bool(cast.get("walk_issued"))
                zone["cast_origin_source"] = cast.get("cast_origin_source")
            zone["axis"] = cast.get("axis")
            zone["rect_axis_from_message"] = cast.get("rect_axis_from_message", False)
            zone["rect_axis_from_cast_position"] = cast.get("rect_axis_from_cast_position", False)
            zone["cast_rect_center"] = cast.get("center") or cast.get("player_center")
            if zone.get("boss_anchored") and zone["cast_rect_center"] is not None:
                zone["source_position"] = zone["center"] = zone["cast_rect_center"]
            zone["rect_uncertain_axis"] = cast.get("rect_uncertain_axis", False)
        self._log_skill_category(zone, source="特效")

    def _register_cast(self, pm: Any, cast: dict, source_position: Any, now: float,
                       player: Any = None, *, source_address: int = 0) -> None:
        skill_id = int(cast.get("skill_id") or 0)
        if skill_id in self.IGNORE_DODGE_SKILLS:
            self._log(f"忽略不可躲技能：系统编号={skill_id}，狂化/溅射不触发走位")
            return
        super()._register_cast(pm, cast, source_position, now, player, source_address=source_address)
        for zone in self._zones.values():
            if (zone.get("skill_id") != cast.get("skill_id")
                    or zone.get("source_address") != source_address
                    or now > float(zone.get("hit_at") or 0) + 0.5):
                continue
            if not zone.get("cast_zone"):
                continue
            self._with_skill_category(zone)
            self._log_skill_category(zone, source="出招动作" if cast.get("source") == "anim" else "技能开始")
            skill_id = int(zone.get("skill_id") or 0)
            self._pad_limu_rect_length(zone)
            if skill_id in self.BOMB_SKILLS and "bomb_caster_position" not in zone:
                # 炸弹实体贴在玩家脚下，方向参考施法者的实时模型，绝不据此改圈心。
                origin, _ = self._caster_pose_reader.read(
                    pm, getattr(self.host, "_bridge", None), source_address, source_position, now,
                    position_only=True)
                zone["bomb_caster_position"] = origin
            if skill_id in BOSS_LARGE_CIRCLES:
                zone["prefer_direct_escape"] = True
                zone["stop_on_effect_gone"] = True
            cast_origin, cast_player = source_position, player
            if skill_id in self.FAN_LIANG_AIMED_SKILLS or skill_id in self.BOSS_ANCHORED_SKILLS:
                if "cast_origin_source" not in zone:
                    origin, facing = self._caster_pose(pm, source_address, source_position, now)
                    zone["cast_origin_source"] = "BOSS 模型施法位置" if origin else "BOSS 单位坐标（兜底）"
                    zone["cast_aim_player"] = tuple(player) if player is not None else None
                    zone["cast_unit_position"] = source_position
                    zone["source_position"] = zone["center"] = origin or source_position
                    zone["cast_model_axis"] = facing
                    if skill_id in BOSS_LARGE_CIRCLES:
                        zone["large_circle_center_verified"] = origin is not None
                    if skill_id == self.FAN_LIANG_FAN and origin is None:
                        zone["fan_forward_uncertainty"] = self.FAN_LIANG_UNKNOWN_ORIGIN_ADVANCE
                    if skill_id == self.FAN_LIANG_RECT and origin is None:
                        zone["rect_forward_uncertainty"] = self.FAN_LIANG_UNKNOWN_ORIGIN_ADVANCE
                cast_origin = zone.get("source_position")
                cast_player = zone.get("cast_aim_player")
            if (skill_id in self.BOSS_ANCHORED_SKILLS
                    and not zone.get("boss_anchored") and cast_origin is not None):
                zone["boss_anchored"] = True
                zone["targeted"] = False
                zone["player_center"] = None
                zone["center"] = tuple(cast_origin)
            dx, dz = float(cast.get("dir_x") or 0), float(cast.get("dir_z") or 0)
            norm = math.hypot(dx, dz)
            facing = zone.get("cast_model_axis")
            aim = self._axis_toward(cast_origin, cast_player)
            if facing is not None and aim is not None and facing[0]*aim[0] + facing[1]*aim[1] < 0.5:
                # 动作刚开始时模型可能还没转到目标方向。
                facing = None
            if zone.get("shape") == "fan":
                if math.isfinite(norm) and norm > 0.1:
                    self._register_fan_axis(zone, dx, dz, norm, cast_player)
                    zone["fan_axis_from_message"] = True
                if not zone.get("verified_fan_axis"):
                    axis = facing or (aim if zone.get("targeted") else None)
                    if axis is not None:
                        self._register_fan_axis(zone, *axis, 1.0, cast_player)
                        zone["fan_axis_estimated"] = True
                continue
            if zone.get("shape") != "rect":
                continue
            if math.isfinite(norm) and norm > 0.1:
                # 动作预警先到、消息后到时更新朝向，但保留施法原点。
                zone["axis"] = (dx / norm, dz / norm)
                zone["rect_axis_from_message"] = True
                zone["rect_uncertain_axis"] = False
            elif not (zone.get("rect_axis_from_message") or zone.get("rect_axis_from_cast_position")):
                zone["axis"] = facing or aim
                zone["rect_uncertain_axis"] = zone["axis"] is None
                zone["rect_axis_from_cast_position"] = zone["axis"] is not None
                zone["rect_axis_estimated"] = zone["axis"] is not None

    @staticmethod
    def _axis_toward(origin: Any, player: Any) -> tuple[float, float] | None:
        if origin is None or player is None:
            return None
        dx, dz = player[0] - origin[0], player[2] - origin[2]
        norm = math.hypot(dx, dz)
        return (dx / norm, dz / norm) if math.isfinite(norm) and norm > 0.1 else None

    _world_point = staticmethod(world_point)

    def _effect_anchor(self, zone: dict, snapshot: dict) -> tuple[Any, str] | None:
        if zone.get("bomb_cast_anchor") is not None:
            return zone["bomb_cast_anchor"], "炸弹施法位置（特效实体跟随角色）"
        if self._is_boss_large_circle(zone):
            # 大圆不能被 boss_anchored 分支锁回出生点。优先保留施法时模型
            # 位置；模型不可读时只在首次取得特效坐标时定圈心，之后不跟人走。
            if zone.get("cast_origin_source") == "BOSS 模型施法位置":
                return zone["source_position"], zone["cast_origin_source"]
            if zone.get("effect_cast_anchor") is None:
                world = self._world_point(snapshot.get("center"))
                owner = self._world_point(snapshot.get("unit_position"))
                anchor = world or owner
                if anchor is not None:
                    zone["effect_cast_anchor"] = anchor
                    zone["effect_cast_anchor_source"] = ("大圆特效世界坐标（施法锚点）" if world
                                                         else "大圆特效实体位置（施法锚点）")
                    zone["large_circle_center_verified"] = True
                    zone["center_source_logged"] = False
            if zone.get("effect_cast_anchor") is not None:
                return zone["effect_cast_anchor"], zone["effect_cast_anchor_source"]
            return zone.get("source_position"), zone.get("cast_origin_source") or "BOSS 单位坐标（兜底）"
        if "prefer_effect_center" not in zone:
            return None
        anchor = zone.get("source_position")
        if zone.get("prefer_effect_center"):
            # 仅接受 EffectDataComponent.WorldPosition；特效单位坐标会跟着实体走。
            world = self._world_point(snapshot.get("center"))
            if (not zone.get("effect_cast_anchor") and world is not None
                    and (not has_horizontal(anchor) or self.distance(world, anchor) <= 12.0)):
                zone["effect_cast_anchor"] = world
                zone.pop("fan_forward_uncertainty", None)
                zone.pop("rect_forward_uncertainty", None)
                zone["center_source_logged"] = False
        if zone.get("effect_cast_anchor") is not None:
            return zone["effect_cast_anchor"], "特效世界坐标（施法锚点）"
        # 没有可信坐标时也不拿移动中的玩家位置重算范围。
        return anchor, zone.get("cast_origin_source") or "BOSS 施法位置"

    def _caster_pose(self, pm: Any, source: int, reference: Any, now: float) -> tuple[tuple | None, tuple | None]:
        return self._caster_pose_reader.read(pm, getattr(self.host, "_bridge", None), source, reference, now)

    @staticmethod
    def _fan_half_angle(zone: dict) -> float | None:
        try:
            angle = float(zone.get("width") or 0.0)
        except (TypeError, ValueError):
            return None
        if not 0.0 < angle <= 180.0:
            return None
        return min(90.0, angle / 2.0)

    def _register_fan_axis(self, zone: dict, dx: float, dz: float, norm: float,
                           player: Any) -> None:
        """技能消息带可信方向时，扇形按真实角度判定，侧面出圈比整圆近得多。"""
        half = self._fan_half_angle(zone)
        if half is None or not math.isfinite(norm) or norm <= 0.1 or player is None:
            return
        axis = (dx / norm, dz / norm)
        center = zone.get("center") or zone.get("source_position")
        if not center:
            return
        vx = float(player[0]) - float(center[0])
        vz = float(player[2]) - float(center[2])
        length = math.hypot(vx, vz)
        if length > 0.1 and (axis[0] * vx + axis[1] * vz) / length < 0.0:
            # 施法方向背对玩家：方向不可信，继续按整圆保守判定。
            return
        zone["verified_fan_axis"] = axis
        zone["verified_fan_half_angle_deg"] = half

    @classmethod
    def _is_boss_large_circle(cls, zone: dict) -> bool:
        return zone.get("shape") == "circle" and zone.get("skill_id") in BOSS_LARGE_CIRCLES

    def _is_bomb(self, zone: dict) -> bool:
        return zone.get("shape") == "circle" and (zone.get("ground_bomb") or zone.get("skill_id") in self.BOMB_SKILLS)

    def _pad_limu_rect_length(self, zone: dict) -> None:
        """512132 配置长 8m 偏短：实战沿轴 12.14m 正中仍吃到 3249 伤害。"""
        if int(zone.get("skill_id") or 0) == self.LIMU_RECT_SKILL and zone.get("shape") == "rect":
            zone["length"] = max(float(zone.get("length") or 0.0), self.LIMU_RECT_MIN_LENGTH)
            # 00:56 横偏 1.5m 即刹车仍吃伤害。只增加已起步的退出余量，
            # 不扩大对未被覆盖角色的触发范围；后续炸弹出口也需避开仍在场的矩形。
            zone.update(exit_margin=0.85, stop_on_effect_gone=True, avoid_path=True)

    def _circle_radius(self, zone: dict) -> float:
        if self._is_boss_large_circle(zone):
            # 20.5m 的出生点误差只在梧竹幽居观察到，不套给奇遇宝藏。
            if zone.get("large_circle_center_verified") or zone.get("skill_id") == 690124:
                return max(6.0, float(zone["radius"])) + self.LIMU_LARGE_CIRCLE_CENTER_PADDING
            return self.LIMU_LARGE_CIRCLE_SAFE_DISTANCE - self.LIMU_LARGE_CIRCLE_MARGIN
        radius = float(zone["radius"])
        if self._is_bomb(zone):
            radius += self.BOMB_PADDING
        return radius

    _swept_fan_contains = staticmethod(swept_fan_contains)

    def _verified_fan(self, zone: dict) -> tuple[float, float, float] | None:
        fan = super()._verified_fan(zone)
        if fan and zone.get("skill_id") == self.FAN_LIANG_FAN:
            return fan[0], fan[1], max(fan[2], self.FAN_LIANG_GUARD_HALF_ANGLE)
        return fan

    def _aimed_contains(self, player: Any, center: Any, zone: dict, margin: float) -> bool:
        if zone.get("skill_id") == self.FAN_LIANG_FAN and zone.get("fan_forward_uncertainty"):
            margin += self.FAN_LIANG_FAN_FALLBACK_MARGIN
        if (zone.get("skill_id") == self.FAN_LIANG_RECT and zone.get("shape") == "rect"
                and zone.get("axis") and not zone.get("rect_uncertain_axis")):
            # 贴身施法不能只越过模型原点就停步。起点后方也保留半个框宽，
            # 前端仍是原来的 8m；新出招和特效接管均按同一投影复核。
            ax, az = zone["axis"]
            dx, dz = player[0] - center[0], player[2] - center[2]
            along, side = dx * ax + dz * az, -dx * az + dz * ax
            half, length = self._fan_liang_rect_limits(zone)
            return -half - margin <= along <= length + margin and abs(side) <= half + margin
        return super()._aimed_contains(player, center, zone, margin)

    def _fan_liang_rect_limits(self, zone: dict) -> tuple[float, float]:
        advance = float(zone.get("rect_forward_uncertainty") or 0.0)
        half = float(zone["width"]) / 2 + (self.FAN_LIANG_RECT_SIDE_UNCERTAINTY if advance else 0.0)
        return half, float(zone.get("length") or zone["radius"]) + advance

    def _zone_escape(self, player: Any, center: Any, zone: dict) -> tuple:
        if self._is_boss_large_circle(zone) or self._is_bomb(zone):
            # 预警、出圈判定和寻路步进统一使用修正半径。
            return super()._zone_escape(player, center, {**zone, "radius": self._circle_radius(zone)})
        geometry = {**zone, "shape": "circle"} if zone.get("rect_uncertain_axis") else zone
        if (zone.get("shape") == "rect" and zone.get("rect_forward_uncertainty")
                and not zone.get("aimed_geometry")):
            geometry = {**geometry, "length": float(zone.get("length") or zone["radius"])
                        + float(zone["rect_forward_uncertainty"]),
                        "width": float(zone["width"]) + 2 * self.FAN_LIANG_RECT_SIDE_UNCERTAINTY}
        if zone.get("shape") == "fan":
            fan = self._verified_fan(zone)
            if fan is None:
                return super()._zone_escape(player, center, {**zone, "shape": "circle"})
            if zone.get("skill_id") == self.FAN_LIANG_FAN:
                # 顶点尚不确定时也要给出可走的出口，不能依赖预设点兜底。
                return super()._zone_escape(player, center, {**zone, "aimed_geometry": True, "axis": fan[:2]})
            advance = float(zone.get("fan_forward_uncertainty") or 0.0)
            if not advance:
                return super()._zone_escape(player, center, zone)
            distance = self.distance(player, center)
            inside = self._swept_fan_contains(player, center, fan, float(zone["radius"]), advance,
                                              INSIDE_TOLERANCE + self.FAN_LIANG_FAN_FALLBACK_MARGIN)
            # The dungeon adapter plans against the whole envelope in _exit_distance.
            return inside, None, distance
        if (zone.get("skill_id") == self.FAN_LIANG_RECT and zone.get("boss_anchored")
                and zone.get("axis") and not zone.get("rect_uncertain_axis")):
            return super()._zone_escape(player, center, {**zone, "aimed_geometry": True})
        result = super()._zone_escape(player, center, geometry)
        if not result[0] and zone.get("shape") == "rect":
            for anchor in self.rect_anchors(zone):
                result = super()._zone_escape(player, anchor, geometry)
                if result[0]:
                    break
        return result

    def _geometry_detail(self, player: Any, center: Any, zone: dict) -> str:
        if zone.get("shape") == "fan":
            x, _, z = center
            fan = self._verified_fan(zone)
            detail = f"扇形 顶点({x:.2f},{z:.2f})，距顶点 {self.distance(player, center):.2f}m / 半径 {zone['radius']:g}m"
            if fan is None:
                return detail + "，朝向未知，按圆检查"
            ax, az, half = fan
            detail += f"，方向({ax:.2f},{az:.2f}) / 防守半角 {math.degrees(half):g}°"
            if zone.get("fan_forward_uncertainty"):
                detail += f"，单位坐标兜底前移窗口 {zone['fan_forward_uncertainty']:g}m"
            return detail
        if self._is_bomb(zone) or self._is_boss_large_circle(zone):
            zone = {**zone, "radius": self._circle_radius(zone)}
        return super()._geometry_detail(player, center, zone)

    @staticmethod
    def rect_anchors(zone: dict) -> list:
        if zone.get("boss_anchored"):
            return []
        return [p for p in (zone.get("cast_rect_center"), zone.get("source_position")) if p is not None]

    def _refresh_player(self, pm: Any, bridge: Any) -> tuple[float, float, float] | None:
        # 正式会话已有按场景校验的移动绑定，复用它读取渲染位置。
        self.host._tick_position()
        # 复用刚校验的角色绑定；不可用时再从当前场景解析，避免沿用旧控制器。
        binding = getattr(self.host, "_position_binding", None)
        if binding is not None and getattr(binding, "manager", None):
            self._manager = int(binding.manager)
            self._transform = int(binding.transform)
        else:
            self._manager = 0
            try:
                from tools.live_pathing import resolve_move_manager

                scene_address = int(getattr(self.host, "_scene_address", 0) or self._scene or 0)
                self._manager = int(resolve_move_manager(pm, bridge, scene_address))
            except Exception:  # noqa: BLE001 — 下一 tick 再试；读取失败不能中断躲避判定
                pass
        return self.host._position

    @staticmethod
    def distance(a: Any, b: Any) -> float:
        return math.hypot(a[0] - b[0], a[2] - b[2])

    def _path_avoids_other_warnings(self, player: Any, direction: tuple[float, float],
                                    length: float, covering: list[tuple]) -> bool:
        if not math.isfinite(length):
            return False
        if getattr(self.host, "_map_id", None) == 1121:
            from tools.live_pathing import wuzhu_clear
            end = (player[0] + direction[0] * length, player[2] + direction[1] * length)
            if wuzhu_clear((player[0], player[2]), end) is False:
                return False
        # 已经走出的大圈在特效消失前仍挡路，不能为靠近点位又从边缘切回去。
        for zone in self._zones.values():
            center = zone.get("_center")
            if (not center or any(item[2] is zone for item in covering)
                    or not (self._is_boss_large_circle(zone) or self._is_bomb(zone))):
                continue
            dx, dz = center[0] - player[0], center[2] - player[2]
            t = min(length, max(0.0, dx * direction[0] + dz * direction[1]))
            if math.hypot(dx - t * direction[0], dz - t * direction[1]) <= self._circle_radius(zone) + INSIDE_TOLERANCE:
                return False
        return super()._path_avoids_other_warnings(player, direction, length, covering)

    def _point_exit(self, player: Any, covering: list[tuple]) -> tuple[tuple[float, float], float] | None:
        """仅在本次必须走位时，用当前 Boss 点给安全、近等长的出口排序。"""
        if not covering or not getattr(self.run, "boss_fight", False):
            return None
        point = getattr(self.run, "point", None)
        anchor = world_point(point.get("position")) if isinstance(point, dict) else None
        zones = [item[2] for item in covering]
        if not anchor or any(not z.get("_center") or z.get("rect_uncertain_axis") or
                             (self._is_boss_large_circle(z) and not z.get("large_circle_center_verified"))
                             for z in zones):
            return None
        owner = min(covering, key=lambda item: item[5])[2]
        previous = owner.get("point_exit_dir")
        # 扇形中轴两侧的距离可能只差几厘米。已经起步时，即使速度暂时
        # 读成 0，也不要为这点差距反向；实际受阻仍由绕障逻辑接管。
        keep_fan_side = (len(zones) == 1 and owner.get("skill_id") == self.FAN_LIANG_FAN
                         and owner.get("walk_issued") and previous is not None)
        directions = [previous, self._axis_toward(player, anchor)]
        for _, _, zone, target, *_ in covering:
            directions.append(self._axis_toward(player, target))
            if zone.get("shape") == "rect" and zone.get("axis"):
                ax, az = zone["axis"]
                directions.extend([(-az, ax), (az, -ax)])
            elif zone.get("skill_id") == self.FAN_LIANG_FAN:
                # 始终比较从施法原点径向后退与左右两条边，不受预设点方向影响。
                directions.append(self._axis_toward(zone["_center"], player))
                fan = self._verified_fan(zone)
                if fan:
                    directions.extend((-nx, -nz) for nx, nz in self._fan_planes(fan))
        directions.extend((math.cos(i * math.pi / 12), math.sin(i * math.pi / 12)) for i in range(24))
        caster = next((z.get("bomb_caster_position") for z in zones if z.get("bomb_caster_position")), None)
        if not caster and self._boss_positions and any(self._is_bomb(z) for z in zones):
            caster = min(self._boss_positions, key=lambda p: self.distance(p, player))
        # 先按几何距离排序，已找到近路后不再逐段探测远端出口。
        rays = [(max(self._exit_distance(player, d, z["_center"], z) for z in zones), d)
                for d in directions if d is not None]
        speed = float(getattr(self.host, "_speed", None) or 0)
        remaining = min(item[0] for item in covering) - time.monotonic()
        extra = self.POINT_EXIT_EXTRA
        if getattr(self.host, "_map_id", None) == self.GUMU_MAP:
            if any(z.get("skill_id") == self.FAN_LIANG_RECT and self.distance(player, z["_center"]) < 2.0
                   for z in zones):
                # 贴身矩形不能为了回点斜穿施法起点。先取最近出口，回点放在命中之后。
                extra = 0.0
            elif not keep_fan_side and self.distance(player, anchor) > self.GUMU_RETURN_THRESHOLD:
                extra = 0.4
        limit, best = math.inf, math.inf
        selected = None
        for need, direction in sorted(rays, key=lambda ray: ray[0]):
            if need > limit or not math.isfinite(need):
                break
            if need <= 0 or not self._path_avoids_other_warnings(player, direction, need, covering):
                continue
            # 对同一出口模拟提前收步；重叠预警必须全都走出，不能只离开其中一个。
            walk = max(0.0, need - self.WALK_BRAKE_ALLOWANCE)
            end = (player[0] + direction[0] * walk, player[1], player[2] + direction[1] * walk)
            if any(not self._route_endpoint_safe(end, z["_center"], {**z, "walk_issued": True}) for z in zones):
                continue
            if selected is None:
                limit = need + 1e-6
                if keep_fan_side or (speed > 0 and remaining > 0.55 + (need + extra) / speed):
                    limit += extra
            if keep_fan_side and direction == previous:
                return direction, need
            gap = self.distance(end, anchor)
            score = gap + 2.0 * need
            if caster:
                # 炸弹四面等距，优先侧移；别为贴点穿过 Boss 或冲到它脚下。
                dx, dz = caster[0] - player[0], caster[2] - player[2]
                t = min(need, max(0.0, dx * direction[0] + dz * direction[1]))
                nearest = math.hypot(dx - t * direction[0], dz - t * direction[1])
                score += 2.0 * max(0.0, self.BOMB_CASTER_SPACING - self.distance(end, caster))
                score += 3.0 * max(0.0, 2.0 - nearest)
            if direction == previous:
                score -= 0.5
            if score < best:
                best, selected = score, (need, direction, gap)
        if selected is None:
            return None
        need, direction, gap = selected
        if previous is None:
            self._log(f"{owner.get('label', '技能')} 出口：预计走 {need:.2f}m，"
                      f"距预设点 {self.distance(player, anchor):.2f}→{gap:.2f}m（预计收步）")
        owner["point_exit_dir"] = direction
        return direction, need

    def _direct_escape_target(self, player: Any, covering: list[tuple]) -> tuple | None:
        direct = super()._direct_escape_target(player, covering)
        if direct is None or not self._is_boss_large_circle(direct[1]):
            return direct
        selected = self._point_exit(player, covering)
        if selected is None:
            return direct
        (dx, dz), need = selected
        return (player[0] + dx * need, player[1], player[2] + dz * need), direct[1], direct[2]

    def _combined_escape(self, player: Any, covering: list[tuple]) -> tuple[tuple[float, float], float] | None:
        selected = self._point_exit(player, covering)
        if selected is not None:
            self._walk_dir = selected[0]
            return selected
        # 无预设 Boss 点或无可靠出口时，维持原有的紧急避让。
        if len(covering) == 1 and self._is_bomb(covering[0][2]):
            zone = covering[0][2]
            center = zone.get("_center")
            boss = zone.get("bomb_caster_position")
            if boss is None and self._boss_positions:
                boss = min(self._boss_positions, key=lambda p: self.distance(p, player))
            if center and self.distance(player, center) < 0.3 and boss is not None:
                away = self._axis_toward(boss, player)
                if away is not None:
                    for angle in (0, 30, -30, 60, -60, 90, -90):
                        c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
                        direction = (away[0]*c - away[1]*s, away[0]*s + away[1]*c)
                        need = self._exit_distance(player, direction, center, zone)
                        if self._path_avoids_other_warnings(player, direction, need, covering):
                            self._walk_dir = direction
                            return direction, need
        chosen = super()._combined_escape(player, covering)
        if getattr(self.host, "_map_id", None) != 1121:
            return chosen
        if chosen and self._path_avoids_other_warnings(player, *chosen, covering):
            return chosen
        # 径向出口贴墙时比较两侧，矩形明确加入另一侧法线；其他预警仍须绕开。
        directions = [(math.cos(i * math.pi / 12), math.sin(i * math.pi / 12)) for i in range(24)]
        zones = [item[2] for item in covering if item[2].get("_center") is not None]
        for zone in zones:
            if zone.get("shape") == "rect" and zone.get("axis"):
                x, z = zone["axis"]
                directions.extend([(-z, x), (z, -x)])
        best = math.inf
        for direction in directions:
            need = max((self._exit_distance(player, direction, z["_center"], z) for z in zones),
                       default=math.inf)
            if 0 < need < best and self._path_avoids_other_warnings(player, direction, need, covering):
                chosen, best = (direction, need), need
                self._walk_dir = direction
        return chosen

    def _rect_short_leg(self, player: Any, covering: list[tuple], direction: tuple,
                        need: float, now: float) -> tuple[tuple, float] | None:
        """古墓单矩形只在起步时验路。读条转特效、角色沿路线推进都沿用同一出口。"""
        from tools.live_pathing import find_path
        zone = covering[0][2]
        start = (player[0], player[2])
        center = zone["_center"]
        goal = zone.get("rect_leg")
        if goal:
            left = math.dist(start, goal)
            remaining, since = zone["rect_progress"]
            if left <= remaining - 0.08:
                zone["rect_progress"] = (left, now)
            elif now - since >= 0.32 and zone.get("walk_issued"):
                # 看离出口还差多少，沿墙擦动不能算已顺利脱困。
                zone.pop("rect_leg")
                self._log(f"古墓矩形：距出口仍有 {left:.2f}m，停止沿用原路，交给绕障")
                return None
            end = (goal[0], player[1], goal[1])
            if left > 0.05 and self._route_endpoint_safe(end, center, zone):
                return ((goal[0] - start[0]) / left, (goal[1] - start[1]) / left), left
            zone.pop("rect_leg")
        if (zone.get("rect_probe_done") or zone.get("walk_issued") or not self._scene or not self._hero
                or self._pm is None or self._bridge is None or not self._manager or need > 4.0
                or self.host._dungeon_nav_blocked()):
            return None
        zone["rect_probe_done"] = True
        ax, az = zone["axis"]
        normal = (-az, ax)
        dot = direction[0] * normal[0] + direction[1] * normal[1]
        other = (az, -ax) if dot >= 0 else normal
        speed = float(getattr(self.host, "_speed", None) or 0)
        for i, ray in enumerate((direction, other)):
            length = need if not i else self._exit_distance(player, ray, center, zone)
            if i and (abs(dot) < 0.7 or length > 4.0 or (length > need + 0.2 and
                    (speed <= 0 or covering[0][0] - now < 0.55 + length / speed))):
                break
            goal = (start[0] + ray[0] * length, start[1] + ray[1] * length)
            stop = (goal[0] - ray[0] * self.WALK_BRAKE_ALLOWANCE, player[1],
                    goal[1] - ray[1] * self.WALK_BRAKE_ALLOWANCE)
            if not self._route_endpoint_safe(stop, center, {**zone, "walk_issued": True}):
                continue
            try:
                data = find_path(self._pm, self._bridge, self._scene, self._hero, start, goal, timeout=0.10)
                path = read_route(data, start, goal)
                raw = read_route({"points": data["points"]}, start, goal) if data.get("points") else path
            except Exception:
                break
            if (not path or not raw or math.dist(path[-1], goal) > 0.65
                    or any(distance_to_leg(pt, start, goal) > 0.55 for pt in (*path, *raw))
                    or not self._route_endpoint_safe((path[-1][0], player[1], path[-1][1]), center, zone)):
                continue
            zone.update(rect_leg=goal, rect_progress=(length, now), point_exit_dir=ray)
            self._log(f"古墓矩形：{'首选未通过，改走另一侧' if i else '首选直达'}，"
                      f"锁定出口 ({goal[0]:.2f}, {goal[1]:.2f})，预计走 {length:.2f}m")
            return ray, length
        return None

    def _avoid_stalled_direction(self, player: Any, covering: list[tuple], direction: tuple,
                                 need: float, now: float) -> tuple[tuple[float, float], float]:
        # 古墓单个矩形：同侧两条斜线都受阻时，最多换一次出口。
        # 新预警或重叠技能必须重新联合规划，不能沿用单招的选择。
        owner = self._walk_owner
        zone = covering[0][2] if len(covering) == 1 else None
        if (zone and zone.get("skill_id") == self.FAN_LIANG_RECT and zone.get("boss_anchored")
                and zone.get("axis") and zone.get("_center") and not zone.get("rect_uncertain_axis")
                and getattr(self.host, "_map_id", None) == self.GUMU_MAP and len(self._zones) == 1):
            leg = self._rect_short_leg(player, covering, direction, need, now)
            if leg is not None:
                return leg
        elif len(self._zones) > 1:
            for item in covering:
                item[2].pop("rect_leg", None)
        if (not owner or not zone or zone.get("skill_id") != self.FAN_LIANG_RECT
                or owner.get("skill_id") != self.FAN_LIANG_RECT or not zone.get("axis")
                or zone.get("rect_uncertain_axis") or not zone.get("_center")):
            return super()._avoid_stalled_direction(player, covering, direction, need, now)
        alternative = zone.get("rect_escape_side")
        if alternative is None:
            anchor = owner.get("obstacle_anchor")
            if (int(owner.get("detour_side") or 0) < 2 or not anchor or owner.get("obstacle_since") is None
                    or now - float(owner["obstacle_since"]) < OBSTACLE_CHECK_SECONDS
                    or math.dist(anchor, (player[0], player[2])) >= OBSTACLE_PROGRESS):
                return super()._avoid_stalled_direction(player, covering, direction, need, now)
            ax, az = zone["axis"]
            bx, bz = owner.get("detour_base") or direction
            alternative = (az, -ax) if -az * bx + ax * bz >= 0 else (-az, ax)
        distance = self._exit_distance(player, alternative, zone["_center"], zone)
        if not zone.get("rect_escape_side"):
            speed = float(getattr(self.host, "_speed", None) or 0)
            if speed <= 0 or covering[0][0] - now <= 0.55 + distance / speed:
                # 临近命中不能再穿回矩形中心；直走最近边界，停止反复斜切。
                return direction, need
        if not self._path_avoids_other_warnings(player, alternative, distance, covering):
            return direction, need
        if not zone.get("rect_escape_side"):
            self._log(f"{zone['label']} 同侧两次绕障仍受阻，换另一侧出口，预计走 {distance:.2f}m")
            zone["rect_escape_side"] = alternative
        return alternative, distance

    def _exit_distance(self, player: Any, direction: tuple, center: Any, zone: dict) -> float:
        if zone.get("shape") == "rect":
            if not zone.get("rect_uncertain_axis"):
                axis = self._rect_axis_of(zone, center, player)
                if axis is not None:
                    if zone.get("skill_id") == self.FAN_LIANG_RECT and zone.get("boss_anchored"):
                        # 只比较两侧和远端，不抄近路穿过 Boss 再停在框的根部。
                        ax, az = axis
                        dx, dz = player[0] - center[0], player[2] - center[2]
                        along, side = dx * ax + dz * az, -dx * az + dz * ax
                        rate_a = direction[0] * ax + direction[1] * az
                        rate_s = -direction[0] * az + direction[1] * ax
                        # 古墓实测：原目标横偏 1.45m，距目标 0.46m 就收步，
                        # 而移动中要横偏超过 1.60m 才能释放控制。指令须跨过两者。
                        margin = max(INSIDE_TOLERANCE, float(zone.get("exit_margin", EXIT_MARGIN)))
                        margin += self.WALK_BRAKE_ALLOWANCE + 0.15
                        half, length = self._fan_liang_rect_limits(zone)
                        end = (length + margin - along) / rate_a if rate_a > 1e-9 else math.inf
                        flank = ((math.copysign(half + margin, rate_s) - side) / rate_s
                                 if abs(rate_s) > 1e-9 else math.inf)
                        return max(0.0, min(end, flank))
                    # 矩形只走左右短边：朝长边跑会一路飞出 BOSS 视野。
                    alignment = abs(float(direction[0]) * axis[0]
                                    + float(direction[1]) * axis[1])
                    # 常规只横移。已受阻后生成的同侧 45° 斜线也要能通过检查，
                    # 否则日志说绕障，实际仍会把原路点重新下发。
                    detour = (self._walk_owner or {}).get("detour_direction")
                    if alignment > (0.71 if direction == detour else 0.35):
                        return float("inf")
            geometry = {**zone, "shape": "circle"} if zone.get("rect_uncertain_axis") else zone
            # 基类按射线与矩形求交，短边出圈只要 1m 左右；不再对多个
            # 锚点取最大值再加 1m，否则贴脸时会多飞一倍。
            if zone.get("skill_id") == self.LIMU_RECT_SKILL and geometry.get("shape") == "rect":
                geometry = {**geometry, "width": float(zone["width"]) + 2 * self.WALK_BRAKE_ALLOWANCE}
            return super()._exit_distance(player, direction, center, geometry)
        fan = self._verified_fan(zone)
        if fan is not None:
            if zone.get("skill_id") == self.FAN_LIANG_FAN:
                # 用同一扇形的侧边/外弧求交。仅延长移动指令，提前收步后
                # 仍须跨过实际出险线；不扩大首次触发范围。
                margin = float(zone.get("exit_margin", EXIT_MARGIN)) + self.WALK_BRAKE_ALLOWANCE
                return super()._exit_distance(player, direction, center, {
                    **zone, "aimed_geometry": True, "axis": fan[:2], "exit_margin": margin})
            advance = float(zone.get("fan_forward_uncertainty") or 0.0)
            if advance:
                margin = INSIDE_TOLERANCE + 0.15 + self.FAN_LIANG_FAN_FALLBACK_MARGIN
                for i in range(1, int(self.FAN_SCAN_DISTANCE * 10) + 1):
                    length = i / 10.0
                    target = (player[0] + direction[0]*length, player[1], player[2] + direction[1]*length)
                    if not self._swept_fan_contains(target, center, fan, float(zone["radius"]), advance, margin):
                        return length
                return math.inf
            return self._fan_exit_distance(player, direction, center, zone, math.degrees(fan[2]))
        # 圆形/扇形/米字：按半径径向出圈。
        vx, vz = float(center[0]) - player[0], float(center[2]) - player[2]
        projection = vx * direction[0] + vz * direction[1]
        perp2 = vx * vx + vz * vz - projection * projection
        margin = (INSIDE_TOLERANCE + self.BOMB_LANDING_MARGIN + self.WALK_BRAKE_ALLOWANCE
                  if self._is_bomb(zone) else 0.5)
        if self._is_boss_large_circle(zone) and zone.get("large_circle_center_verified"):
            # 联合规划和径向直走必须使用同一个命令半径，不能为了靠点缩小出圈留量。
            margin = MARGIN
        radius = self._circle_radius(zone) + margin
        if perp2 >= radius * radius:
            return 0.0
        return max(0.0, projection + math.sqrt(max(0.0, radius * radius - perp2)))

    def _fan_exit_distance(self, player: Any, direction: tuple, center: Any,
                           zone: dict, half_deg: float) -> float:
        """沿指定方向走到扇形边界（侧边或外弧）所需的距离。"""
        axis = zone["verified_fan_axis"]
        cos_half = math.cos(math.radians(half_deg))
        limit = float(zone.get("radius") or 0.0) + 0.5
        step = 0.1
        steps = max(1, int(math.ceil((limit + 1.0) / step)))
        for index in range(1, steps + 1):
            distance = index * step
            px = float(player[0]) + direction[0] * distance
            pz = float(player[2]) + direction[1] * distance
            vx, vz = px - float(center[0]), pz - float(center[2])
            length = math.hypot(vx, vz)
            if length > limit:
                return distance
            if length > 1e-6 and (vx * axis[0] + vz * axis[1]) / length < cos_half:
                # 加 0.35m 越过判定容差，避免落点停在边界上。
                return distance + 0.35
        return limit
