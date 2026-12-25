"""正式副本：复用 dev 技能识别，以共享寻路步行完成躲避。"""
from __future__ import annotations

import math
import time
from typing import Any

from tools.aimed_skill_geometry import swept_fan_contains, world_point
from tools.skill_dodge import (
    BOSS_LARGE_CIRCLES, IGNORE_DODGE_SKILLS as SHARED_IGNORE_DODGE_SKILLS, INSIDE_TOLERANCE, MARGIN, SkillDodge, has_horizontal,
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
    BOMB_CASTER_SPACING = 5.5
    BOMB_LANDING_MARGIN = 0.15
    # 范亮极的单位坐标在两次走近玩家后仍停在台阶上。模型读不到时，
    # 沿初始施法方向检查一段可能的顶点范围，优先从侧边短闪。
    FAN_LIANG_UNKNOWN_ORIGIN_ADVANCE = 3.0
    # 单位坐标和朝向都是估计值时，扇形边缘需要额外留出误差。
    FAN_LIANG_FAN_FALLBACK_MARGIN = 0.6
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
        super().__init__(catalog, lambda message: host._log("副本躲避", message),
                         path_move=self._path_move_hook)

    def _path_move_hook(self, pm: Any, bridge: Any, before: Any, target_xz: Any,
                        scene_address: int, hero: int) -> Any:
        return self.host._dungeon_dodge_step(
            pm, bridge, before, target_xz, scene_address, hero
        )

    @classmethod
    def skill_category(cls, zone: dict[str, Any]) -> str:
        """返回日志和截图共用的可读技能类别。"""
        skill_id = int(zone.get("skill_id") or 0)
        known = cls.SKILL_CATEGORIES.get(skill_id)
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

    @classmethod
    def _with_skill_category(cls, zone: dict[str, Any]) -> dict[str, Any]:
        zone["skill_category"] = cls.skill_category(zone)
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
            zone["axis"] = None
            if skill_id == self.FAN_LIANG_RECT:
                zone["rect_uncertain_axis"] = True
            elif cast is None:
                zone["fan_forward_uncertainty"] = self.FAN_LIANG_UNKNOWN_ORIGIN_ADVANCE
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
            if skill_id == self.LIMU_RECT_SKILL:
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

    def _zone_escape(self, player: Any, center: Any, zone: dict) -> tuple:
        if self._is_boss_large_circle(zone) or self._is_bomb(zone):
            # 预警、出圈判定和寻路步进统一使用修正半径。
            return super()._zone_escape(player, center, {**zone, "radius": self._circle_radius(zone)})
        geometry = {**zone, "shape": "circle"} if zone.get("rect_uncertain_axis") else zone
        if zone.get("shape") == "rect" and zone.get("rect_forward_uncertainty"):
            geometry = {**geometry, "length": float(zone.get("length") or zone["radius"])
                        + float(zone["rect_forward_uncertainty"]),
                        "width": float(zone["width"]) + 2 * self.FAN_LIANG_RECT_SIDE_UNCERTAINTY}
        if zone.get("shape") == "fan":
            fan = self._verified_fan(zone)
            if fan is None:
                return super()._zone_escape(player, center, {**zone, "shape": "circle"})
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
            ax, az = zone["axis"]
            along = (player[0] - center[0])*ax + (player[2] - center[2])*az
            if along < -INSIDE_TOLERANCE:
                return False, None, self.distance(player, center)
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
            detail += f"，方向({ax:.2f},{az:.2f}) / 角度 {2 * math.degrees(half):g}°"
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
        directions = [previous, self._axis_toward(player, anchor)]
        for _, _, zone, target, *_ in covering:
            directions.append(self._axis_toward(player, target))
            if zone.get("shape") == "rect" and zone.get("axis"):
                ax, az = zone["axis"]
                directions.extend([(-az, ax), (az, -ax)])
        directions.extend((math.cos(i * math.pi / 12), math.sin(i * math.pi / 12)) for i in range(24))
        caster = next((z.get("bomb_caster_position") for z in zones if z.get("bomb_caster_position")), None)
        if not caster and self._boss_positions and any(self._is_bomb(z) for z in zones):
            caster = min(self._boss_positions, key=lambda p: self.distance(p, player))
        # 先按几何距离排序，已找到近路后不再逐段探测远端出口。
        rays = [(max(self._exit_distance(player, d, z["_center"], z) for z in zones), d)
                for d in directions if d is not None]
        speed = float(getattr(self.host, "_speed", None) or 0)
        remaining = min(item[0] for item in covering) - time.monotonic()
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
                # 临近命中或速度未知时，只在等距出口中选。
                limit = need + 1e-6
                if speed > 0 and remaining > 0.55 + (need + self.POINT_EXIT_EXTRA) / speed:
                    limit += self.POINT_EXIT_EXTRA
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

    def _exit_distance(self, player: Any, direction: tuple, center: Any, zone: dict) -> float:
        if zone.get("shape") == "rect":
            if not zone.get("rect_uncertain_axis"):
                axis = self._rect_axis_of(zone, center, player)
                if axis is not None:
                    if zone.get("skill_id") == self.FAN_LIANG_RECT and zone.get("boss_anchored"):
                        # 该技能从 Boss 向前延伸。短边和 Boss 身后的端点都是候选出口。
                        ax, az = axis
                        dx, dz = player[0] - center[0], player[2] - center[2]
                        along, side = dx * ax + dz * az, -dx * az + dz * ax
                        rate_a = direction[0] * ax + direction[1] * az
                        rate_s = -direction[0] * az + direction[1] * ax
                        margin = INSIDE_TOLERANCE + 0.15
                        half_width = float(zone["width"]) / 2
                        if zone.get("rect_forward_uncertainty"):
                            half_width += self.FAN_LIANG_RECT_SIDE_UNCERTAINTY
                        limits = ((along, -margin, float(zone.get("length") or zone["radius"])
                                   + float(zone.get("rect_forward_uncertainty") or 0.0) + margin, rate_a),
                                  (side, -half_width - margin, half_width + margin, rate_s))
                        exits = [(high - value) / rate if rate > 0 else (low - value) / rate
                                 for value, low, high, rate in limits if abs(rate) > 1e-9]
                        return max(0.0, min(exits)) if exits else math.inf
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
