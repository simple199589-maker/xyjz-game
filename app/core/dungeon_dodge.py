"""正式副本：复用 dev 技能识别，以瞬移和短距离真实走动完成躲避。"""
from __future__ import annotations

import json
import math
import time
from typing import Any, Callable

from tools.aimed_skill_geometry import swept_fan_contains, world_point
from tools.skill_dodge import INSIDE_TOLERANCE, SkillDodge, has_horizontal


class DungeonDodge(SkillDodge):
    # 扇形、矩形和 512134 大圆从 BOSS 身下展开；只有脚下炸弹以玩家为圆心。
    FAN_LIANG_FAN = 521162
    FAN_LIANG_RECT = 521163
    FAN_LIANG_BOMB = 521164
    FAN_LIANG_AIMED_SKILLS = {FAN_LIANG_FAN, FAN_LIANG_RECT}
    FAN_LIANG_SKILLS = FAN_LIANG_AIMED_SKILLS | {FAN_LIANG_BOMB}
    BOSS_ANCHORED_SKILLS = {512132, 512134, FAN_LIANG_RECT}
    LIMU_LARGE_CIRCLE = 512134
    BOMB_SKILLS = {512133, FAN_LIANG_BOMB}
    BOMB_PADDING = 0.5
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
    PULL_DISTANCE = 1.0
    PULL_LANDING_LIMIT = 1.8
    CIRCLE_PULL_RADIAL_MARGIN = 0.15
    PULL_READBACK_MARGIN = 0.25
    # 瞬移只够离开技能范围并留出余量；不允许穿到 BOSS 背后或飞出场地。
    MAX_TELEPORT_DISTANCE = 10.0
    # 躲避落点尽量保持在距 BOSS 8~10m 的外圈，避免刚出小圈又贴回 BOSS 身边。
    ESCAPE_STANDOFF_MIN = 8.0
    ESCAPE_STANDOFF_TARGET = 9.0
    ESCAPE_STANDOFF_MAX = 10.0
    # 落点离开技能边界后的余量（米）；_exit_distance 已含 0.5m 边界余量。
    EXIT_EXTRA = 0.0
    # 相比最短出圈方向最多多飞这么多米：不能为了贴近 BOSS 从圆心对侧
    # 穿出去，小圆圈会被瞬移成两三倍距离。
    TELEPORT_OVERSHOOT = 1.0
    CAST_REACTION_DELAY = 0.2
    CAST_REACTION_DEADLINE = 1.2

    # 副本里同一套圆形特效可能被多个技能复用，复盘时只打印 shape 和
    # 技能 ID 不够直观。类别由技能 ID 优先决定，未知技能再按几何属性兜底。
    SKILL_CATEGORIES = {
        512132: "Boss来源矩形（技能1）",
        512133: "玩家脚下炸弹圆圈（技能2）",
        512134: "Boss身下大圆圈（技能3）",
        FAN_LIANG_FAN: "Boss来源扇形",
        FAN_LIANG_RECT: "Boss来源矩形",
        FAN_LIANG_BOMB: "玩家脚下炸弹圆圈",
    }

    def __init__(self, catalog: Any, run: Any, host: Any) -> None:
        self.run = run
        self.host = host
        super().__init__(catalog, lambda message: host._log("副本躲避", message),
                         teleport_escape=self.escape)
        # 读条圈和特效圈可能来自不同的实体地址；保留最近一次成功
        # 躲避的几何锚点，避免同一技能接管时再次瞬移。
        self._recent_escapes: list[tuple[int, int, tuple[float, float, float], float]] = []
        self._escape_side = 0
        point = getattr(run, "point", None)
        self.origin = tuple(point["position"]) if isinstance(point, dict) else None
        bounds_reader = getattr(host, "_current_map_bounds", None)
        self.bounds = bounds_reader() if callable(bounds_reader) else None
        self.grid = None
        self._grid_trusted = True
        self._bounds_trusted = True
        self.capture = None
        from app.core.build_profile import verbose_diagnostics

        if verbose_diagnostics():
            try:
                from app.core.dungeon_capture import DungeonCaptureRecorder
                self.capture = DungeonCaptureRecorder(host)
            except Exception:
                pass
        resource = getattr(host, "_map_resource_name", None)
        if isinstance(resource, str) and resource:
            from tools.map_walkable import load_collision
            try:
                self.grid = load_collision(resource)
            except (OSError, KeyError, ValueError):
                pass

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
            follows_player = (world is None and bomb.get("dungeon_escaped_at") and player is not None
                              and effect_center is not None and self.distance(effect_center, player) <= 1.0)
            if (bomb.get("skill_id") in self.BOMB_SKILLS and anchor is not None
                    and effect_center is not None
                    and (self.distance(anchor, effect_center) <= 1.0 or follows_player)):
                # 无技能编号的地面红圈接管了这枚炸弹，保留出圈判定的半径和留量。
                zone.update(skill_id=bomb["skill_id"], ground_bomb=True,
                            radius=max(float(zone["radius"]), float(bomb["radius"])))
                if follows_player:
                    zone.update(center=anchor, player_center=anchor, bomb_cast_anchor=anchor)
                if bomb.get("dungeon_escaped_at"):
                    zone["dungeon_escaped_at"] = bomb["dungeon_escaped_at"]
                skill_id = bomb["skill_id"]
            else:
                # 不相关的预警不能让基类丢掉仍在生效的原炸弹。
                self._zones[bomb_key] = bomb
        matched_casts = [z for z in casts if z.get("skill_id") == skill_id]
        cast = matched_casts[0] if len(matched_casts) == 1 else None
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
        if self._is_limu_large_circle(zone):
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
        zone["retain_outside"] = True
        if cast is not None and cast.get("dungeon_escaped_at"):
            zone["dungeon_escaped_at"] = cast["dungeon_escaped_at"]
        # 特效实体有时换了 source_address，无法从 cast_zone 继承标记。
        # 用技能 ID + 空间锚点关联，且只保留短时间窗口，避免误合并下一次施法。
        if not zone.get("dungeon_escaped_at"):
            skill_id = int(zone.get("skill_id") or 0)
            candidates = [zone.get("center"), zone.get("player_center"), source_position]
            for saved_skill, saved_address, saved_center, saved_at in reversed(self._recent_escapes):
                if saved_skill != skill_id or now - saved_at > 2.0:
                    continue
                if saved_address and source_address and saved_address != source_address:
                    # 地址不同允许继续用几何锚点匹配；下面的距离检查是硬条件。
                    pass
                if any(point is not None and self.distance(point, saved_center) <= 3.0
                       for point in candidates):
                    zone["dungeon_escaped_at"] = saved_at
                    break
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
            cast_origin, cast_player = source_position, player
            if skill_id in self.FAN_LIANG_AIMED_SKILLS or skill_id == self.LIMU_LARGE_CIRCLE:
                if "cast_origin_source" not in zone:
                    origin, facing = self._caster_pose(pm, source_address, source_position, now)
                    zone["cast_origin_source"] = "BOSS 模型施法位置" if origin else "BOSS 单位坐标（兜底）"
                    zone["cast_aim_player"] = tuple(player) if player is not None else None
                    zone["cast_unit_position"] = source_position
                    zone["source_position"] = zone["center"] = origin or source_position
                    zone["cast_model_axis"] = facing
                    if skill_id == self.LIMU_LARGE_CIRCLE:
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
            elif not (zone.get("rect_axis_from_message") or zone.get("rect_axis_from_cast_position")
                      or zone.get("dungeon_escaped_at")):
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
        if self._is_limu_large_circle(zone):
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
        # 没有可信坐标时也不拿已瞬移的玩家位置重算范围。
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
    def _is_limu_large_circle(cls, zone: dict) -> bool:
        return zone.get("shape") == "circle" and zone.get("skill_id") == cls.LIMU_LARGE_CIRCLE

    def _is_bomb(self, zone: dict) -> bool:
        return zone.get("shape") == "circle" and (zone.get("ground_bomb") or zone.get("skill_id") in self.BOMB_SKILLS)

    def _pad_limu_rect_length(self, zone: dict) -> None:
        """512132 配置长 8m 偏短：实战沿轴 12.14m 正中仍吃到 3249 伤害。"""
        if int(zone.get("skill_id") or 0) == self.LIMU_RECT_SKILL and zone.get("shape") == "rect":
            zone["length"] = max(float(zone.get("length") or 0.0), self.LIMU_RECT_MIN_LENGTH)

    def _circle_radius(self, zone: dict) -> float:
        if self._is_limu_large_circle(zone):
            if zone.get("large_circle_center_verified"):
                return max(6.0, float(zone["radius"])) + self.LIMU_LARGE_CIRCLE_CENTER_PADDING
            return self.LIMU_LARGE_CIRCLE_SAFE_DISTANCE - self.LIMU_LARGE_CIRCLE_MARGIN
        radius = float(zone["radius"])
        if self._is_bomb(zone):
            radius += self.BOMB_PADDING
        return radius

    _swept_fan_contains = staticmethod(swept_fan_contains)

    def _zone_escape(self, player: Any, center: Any, zone: dict) -> tuple:
        if self._is_limu_large_circle(zone) or self._is_bomb(zone):
            # 预警、实际落点回读和短牵引统一使用修正半径。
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
        if self._is_bomb(zone) or self._is_limu_large_circle(zone):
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
        return self.host._position

    def _halt_attack(self, pm: Any, bridge: Any, zone: dict, scene_address: int = 0) -> None:
        bridge.pause_auto_attack(scene_address=scene_address)
        zone["halted"] = True

    def walk(self, target: tuple[float, float, float]) -> dict:
        from tools.live_pathing import resolve_move_manager
        from tools.mail_object_reader import _read_ptr

        pm, bridge = self.host._pm, self.host._bridge
        self._hero = _read_ptr(pm, self.host._scene_address + 104)
        self._manager = resolve_move_manager(pm, bridge, self.host._scene_address)
        state = {}
        bridge.pause_auto_attack(scene_address=self.host._scene_address)
        # 只下发 StartMoveByPoint 会被残留的攻击动作/MoveState=2 拒绝。
        self._break_attack_animation(pm, state)
        position = getattr(self.host, "_position", None)
        nearby = position is not None and self.distance(target, position) <= 0.3
        attempts = 1 if nearby else 2
        data: dict = {}
        response = ""
        for attempt in range(attempts):
            self._force_move_state(pm, state)
            response = bridge.hero_start_move_by_point(manager_address=self._manager,
                                                       target=target, timeout=8.0)
            if not isinstance(response, str):
                data = {}
                break
            try:
                data = json.loads(response)
            except (TypeError, ValueError):
                data = {}
                break
            if int(data.get("active") or 0) != 0 or attempt + 1 >= attempts:
                break
            # active=0 表示移动没起步：短间隔后强制移动态再发一次。
            time.sleep(0.06)
            self._break_attack_animation(pm, state)
        self._force_move_state(pm, state)
        self.host._log("副本躲避", f"牵引已下发：目标 {tuple(round(v, 2) for v in target)}，"
                       f"响应 {response} {self._state_detail(pm)}")
        collect = getattr(self.host, "_combat_event", None)
        if callable(collect):
            collect("pull_command", target=target, response=data,
                    stage=getattr(self.run, "stage", None))
        return data

    def stop_pull(self, player: tuple[float, float, float]) -> None:
        if not self._manager:
            return
        # 不调用 walk()：停步时不能再次暂停攻击、解除动作或强制置回移动态。
        self.host._bridge.hero_start_move_by_point(manager_address=self._manager, target=player)

    def _check_arena_reference(self, player: Any) -> None:
        # 静态碰撞缓存可能只覆盖地图的一部分（例如梧竹幽居的屋顶在缓存之外）。
        # 缓存连当前角色都容不下时，不能用它的外框把短出口裁掉。
        was_trusted = self._bounds_trusted
        if self.bounds is not None:
            xmin, xmax, zmin, zmax = self.bounds
            self._bounds_trusted = xmin <= player[0] <= xmax and zmin <= player[2] <= zmax
            if was_trusted and not self._bounds_trusted:
                self.host._log("副本躲避", f"角色 ({player[0]:.2f}, {player[2]:.2f}) 在碰撞缓存外，"
                               f"停用缓存外框 X[{xmin:.2f}, {xmax:.2f}] Z[{zmin:.2f}, {zmax:.2f}]，"
                               "落点仍检查客户端寻路")
        if self.grid is not None:
            from tools.map_walkable import is_walkable
            self._grid_trusted = (self._bounds_trusted
                                  and is_walkable(self.grid, player[0], player[2]))

    def in_arena(self, point: tuple) -> bool:
        if self.bounds is not None and self._bounds_trusted:
            xmin, xmax, zmin, zmax = self.bounds
            if not (xmin + 1 <= point[0] <= xmax - 1 and zmin + 1 <= point[2] <= zmax - 1):
                return False
        if self.grid is not None and self._grid_trusted:
            from tools.map_walkable import is_walkable
            if not is_walkable(self.grid, point[0], point[2]):
                return False
        # 没有网格时也不能无限向外漂移；该原点在每个编排点开始时固定。
        # 大圆圈要站到离 BOSS 17m 处，外圈限制相应放宽。
        limit = 24.0
        if any(self._is_limu_large_circle(zone) for zone in self._zones.values()):
            limit += self.LIMU_LARGE_CIRCLE_SAFE_DISTANCE
        return self.origin is None or self.distance(point, self.origin) <= limit

    @staticmethod
    def distance(a: Any, b: Any) -> float:
        return math.hypot(a[0] - b[0], a[2] - b[2])

    def safe(self, point: tuple[float, float, float]) -> bool:
        return self.unsafe_reason(point) is None

    def _open_space(self, point: tuple) -> int:
        """可信碰撞网格附近可走采样数；缺失地图不猜测哪侧更空。"""
        if self.grid is None or not self._grid_trusted:
            return 0
        from tools.map_walkable import is_walkable
        return sum(is_walkable(self.grid, point[0] + radius * math.cos(i * math.tau / 16),
                               point[2] + radius * math.sin(i * math.tau / 16))
                   for radius in (0.6, 1.2, 1.8) for i in range(16))

    def unsafe_reason(self, point: tuple[float, float, float]) -> str | None:
        # 同一次施法躲过以后，后续落点和牵引仍不能进入它的范围。
        if not self.in_arena(point):
            return "落点在障碍物或场地外"
        bosses = self._boss_positions or [z["source_position"] for z in self._zones.values()
                                         if z.get("source_position") is not None and z.get("shape") == "rect"]
        boss_clearance = 1.0 if any((z.get("boss_anchored") and z.get("shape") == "rect")
                                    or (z.get("skill_id") == self.FAN_LIANG_FAN
                                        and self._verified_fan(z) is not None)
                                    for z in self._zones.values()) else 3.0
        cast_bosses = [z["source_position"] for z in self._zones.values()
                       if z.get("cast_origin_source") == "BOSS 模型施法位置" and z.get("source_position") is not None]
        if any(self.distance(point, boss) < boss_clearance for boss in (*bosses, *cast_bosses)):
            return "落点离 BOSS 过近"
        for zone in self._zones.values():
            center = zone.get("_center")
            if center is not None and self._zone_escape(point, center, zone)[0]:
                return f"落点仍被技能覆盖（{zone.get('label') or zone.get('skill_id') or '未知技能'}）"
        return None

    def pull_path_safe(self, start: tuple, target: tuple) -> bool:
        count = max(1, math.ceil(self.distance(start, target) / 0.2))
        return all(self.safe(tuple(a + (b - a) * i / count for a, b in zip(start, target)))
                   for i in range(1, count + 1))

    @property
    def verify_pull_navigation(self) -> bool:
        return any(z.get("skill_id") in self.FAN_LIANG_SKILLS
                   and z.get("_center") is not None for z in self._zones.values())

    def _pull_route_safe(self, start: tuple, goal: tuple, route: list[tuple[float, float]],
                         budget: float) -> bool:
        points = [start, *((x, start[1], z) for x, z in route), goal]
        legs = list(zip(points, points[1:]))
        return (sum(self.distance(a, b) for a, b in legs) <= budget
                and all(self.pull_path_safe(a, b) for a, b in legs))

    def circle_pull_near_landing(self, player: tuple, landing: tuple, center: tuple) -> bool:
        return (self.distance(player, landing) <= self.PULL_LANDING_LIMIT
                and self.distance(player, center) >= self.distance(landing, center) - self.CIRCLE_PULL_RADIAL_MARGIN
                and self.distance(player, center) <= self.distance(landing, center) + self.CIRCLE_PULL_RADIAL_MARGIN)

    def circle_pull_readback_ok(self, start: tuple, player: tuple, landing: tuple, center: tuple) -> bool:
        margin = self.PULL_READBACK_MARGIN
        return (self.distance(start, player) <= self.PULL_DISTANCE + margin
                and self.distance(player, center) >= self.distance(landing, center) - margin
                and self.distance(player, landing)
                <= max(self.PULL_LANDING_LIMIT, self.distance(start, landing)) + margin
                and self.distance(player, center)
                <= max(self.distance(landing, center) + self.CIRCLE_PULL_RADIAL_MARGIN,
                       self.distance(start, center)) + margin)

    def pull_target(self, player: tuple[float, float, float], attempt: int = 0, *,
                    landing: tuple | None = None, tried: list | None = None,
                    rectangle_sources: tuple = (), circle_center: tuple | None = None,
                    check_navigation: bool = False) -> tuple[float, float, float]:
        centers = [z["_center"] for z in self._zones.values() if z.get("_center") is not None]
        # 优先沿最近范围的切向迈一步，避免小圆圈出圈后再向外多跑一段。
        center = circle_center or (min(centers, key=lambda c: math.dist(player, c)) if centers else player)
        tangent = math.atan2(player[2] - center[2], player[0] - center[0]) + math.pi / 2
        length = self.PULL_DISTANCE if not attempt else 1.5
        landing_limit = self.PULL_LANDING_LIMIT
        radial_limit = math.inf
        recovering = False
        if circle_center is not None:
            landing = landing if landing is not None else player
            length = self.PULL_DISTANCE
            recovering = not self.circle_pull_near_landing(player, landing, center)
            # 坐标被推远时，只允许短步往原落点收回，不能以跳变后的点向外扩预算。
            landing_limit = max(landing_limit, self.distance(player, landing) - 0.2)
            radial_limit = max(self.distance(landing, center) + self.CIRCLE_PULL_RADIAL_MARGIN,
                               self.distance(player, center) - 0.2)
            if recovering:
                tangent = math.atan2(landing[2] - player[2], landing[0] - player[0])
                # 快回到落点时缩短最后一段；仍须比客户端约 0.25m 的停步距离多留余量。
                length = min(length, max(0.65, self.distance(player, landing)))
        candidates = []
        for i in range(16):
            angle = tangent + i * math.tau / 16
            target = (player[0] + length * math.cos(angle), player[1],
                      player[2] + length * math.sin(angle))
            if ((landing is not None and self.distance(target, landing) > landing_limit)
                    or (circle_center is not None and self.distance(target, center)
                        < self.distance(landing, center) - self.CIRCLE_PULL_RADIAL_MARGIN)
                    or self.distance(target, center) > radial_limit
                    or any(self.distance(target, old) < 0.55 for old in tried or ())
                    or any(self.distance(target, src) < self.distance(player, src) - 0.05
                           for src in rectangle_sources)):
                continue
            if self.pull_path_safe(player, target):
                candidates.append(target)
        if circle_center is not None:
            if not recovering:
                radius = self.distance(landing, center)
                candidates.sort(key=lambda p: (round(abs(self.distance(p, center) - radius), 3),
                                               self.distance(p, self.origin or player)))
            else:
                def recovery_rank(target: tuple) -> tuple:
                    stop = tuple(a + (b - a) * (1 - 0.25 / length) for a, b in zip(player, target))
                    return (not self.circle_pull_near_landing(stop, landing, center),
                            self.distance(target, landing), self.distance(target, center))

                candidates.sort(key=recovery_rank)
        elif self.origin is not None:
            candidates.sort(key=lambda p: self.distance(p, self.origin))
        if not recovering and candidates:
            # 空间只在距离相近的安全牵引中比较，不推翻圆形回拉约束。
            best = candidates[0]
            if circle_center is not None:
                reference = abs(self.distance(best, center) - self.distance(landing, center))
                primary = lambda p: abs(self.distance(p, center) - self.distance(landing, center))
            elif self.origin is not None:
                reference = self.distance(best, self.origin)
                primary = lambda p: self.distance(p, self.origin)
            else:
                reference = 0.0
                primary = lambda p: 0.0
            near = [p for p in candidates if primary(p) <= reference + 0.2]
            rest = [p for p in candidates if primary(p) > reference + 0.2]
            near.sort(key=lambda p: (-self._open_space(p),
                                     (1 if self._escape_side % 2 else -1) *
                                     ((p[0] - player[0]) * math.sin(tangent)
                                      - (p[2] - player[2]) * math.cos(tangent))))
            candidates = near + rest
        if not check_navigation and candidates:
            return candidates[0]
        for candidate in candidates[:3]:
            def route_ok(route: list[tuple[float, float]]) -> bool:
                if not self._pull_route_safe(player, candidate, route, length + 0.5):
                    return False
                return circle_center is None or all(
                    self.circle_pull_readback_ok(player, (x, player[1], z), landing, center)
                    for x, z in route)

            verdict = self._landing_reachable(candidate, start=player, route_ok=route_ok)
            if verdict is True:
                return candidate
            if verdict is None:
                break
        raise RuntimeError("安全落点附近暂时没有可用的牵引方向，等待预警变化")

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
                    if alignment > 0.35:
                        return float("inf")
            geometry = {**zone, "shape": "circle"} if zone.get("rect_uncertain_axis") else zone
            # 基类按射线与矩形求交，短边出圈只要 1m 左右；不再对多个
            # 锚点取最大值再加 1m，否则贴脸时会多飞一倍。
            return super()._exit_distance(player, direction, center, geometry)
        fan = self._verified_fan(zone)
        if fan is not None:
            advance = float(zone.get("fan_forward_uncertainty") or 0.0)
            if advance:
                margin = INSIDE_TOLERANCE + 0.15 + self.FAN_LIANG_FAN_FALLBACK_MARGIN
                for i in range(1, int(self.MAX_TELEPORT_DISTANCE * 10) + 1):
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
        margin = INSIDE_TOLERANCE + self.BOMB_LANDING_MARGIN if self._is_bomb(zone) else 0.5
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

    def _boss_anchor(self, player: Any) -> Any:
        """选离玩家最近的 BOSS/施法者位置，作为「落点尽量能攻击到」的参照。"""
        positions = [tuple(p) for p in self._boss_positions if p is not None]
        if not positions:
            positions = [tuple(z["source_position"]) for z in self._zones.values()
                         if z.get("source_position") is not None]
        if not positions:
            return self.origin
        return min(positions, key=lambda p: self.distance(player, p))

    def _landing_reachable(self, target: Any, *, start: Any = None,
                           route_ok: Callable[[list[tuple[float, float]]], bool] | None = None) -> bool | None:
        """落点是否在客户端导航网格上（``None`` 表示暂时无法校验）。

        ``SetPosition`` 瞬移不经过碰撞，落进墙体后服务器不接受这个位置，
        真身会留在技能里吃满伤害。碰撞网格只做初筛，客户端 A* 还要
        验证两端没有被吸附到远处；不可用时返回未知。
        """
        if self.grid is not None and self._grid_trusted:
            from tools.map_walkable import is_walkable
            if not is_walkable(self.grid, target[0], target[2]):
                return False
        host = self.host
        pm = getattr(host, "_pm", None)
        bridge = getattr(host, "_bridge", None)
        scene = int(getattr(host, "_scene_address", 0) or 0)
        player = start if start is not None else getattr(host, "_position", None)
        if pm is None or bridge is None or not scene or not player:
            return None
        try:
            from tools.live_pathing import find_path
            from tools.mail_object_reader import _read_ptr

            hero = _read_ptr(pm, scene + 104)
            data = find_path(pm, bridge, scene, hero,
                             (float(player[0]), float(player[2])),
                             (float(target[0]), float(target[2])), timeout=0.25)
        except Exception:  # noqa: BLE001
            # 导航读取/寻路超时不能作为可通行证据。
            return None
        points = data.get("points") or []
        if not points:
            return False
        try:
            first = (float(points[0][0]), float(points[0][1]))
            last = (float(points[-1][0]), float(points[-1][1]))
        except (TypeError, ValueError, IndexError, KeyError):
            return False
        goal = (float(target[0]), float(target[2]))
        # 客户端返回的点序可能是正向也可能是反向：两端都看一下。
        origin = (float(player[0]), float(player[2]))
        forward = math.dist(first, origin) <= 0.6 and math.dist(last, goal) <= 0.6
        reverse = math.dist(last, origin) <= 0.6 and math.dist(first, goal) <= 0.6
        if route_ok is None or not (forward or reverse):
            return forward or reverse
        try:
            route = [(float(p[0]), float(p[1])) for p in points]
        except (TypeError, ValueError, IndexError, KeyError):
            return False
        return ((forward and route_ok(route)) or (reverse and route_ok(route[::-1])))

    def _remember_escape(self, zones: list[dict], now: float) -> None:
        for zone in zones:
            center = zone.get("_center") or zone.get("center") or zone.get("player_center")
            if center is None or len(center) < 3:
                continue
            try:
                saved = (int(zone.get("skill_id") or 0), int(zone.get("source_address") or 0),
                         tuple(float(v) for v in center[:3]), float(now))
            except (TypeError, ValueError):
                continue
            self._recent_escapes.append(saved)
        cutoff = float(now) - 2.0
        self._recent_escapes = [item for item in self._recent_escapes if item[3] >= cutoff]

    def _standoff_landing(
        self,
        player: Any,
        target: Any,
        pull: Any,
        length: float,
        boss: Any,
        rectangle_sources: tuple,
        circle_center: Any,
    ) -> tuple[Any, Any, float]:
        """把刚出小圈的落点再往外推到距 BOSS 8~10m，避免贴脸吃后续技能。

        落点始终从 Boss 坐标计算：先试原出圈方向，再试 Boss 背身方向
        （远离玩家的一侧）和两侧；某个方向不可达时换下一个，而不是
        退回距 Boss 只有两三米的旧落点。
        """
        if boss is None or not target:
            return target, pull, length
        current = self.distance(target, boss)
        if current >= self.ESCAPE_STANDOFF_MIN:
            return target, pull, length
        directions: list[tuple[float, float]] = []

        def add_direction(vx: float, vz: float) -> None:
            norm = math.hypot(vx, vz)
            if norm < 0.1:
                return
            direction = (vx / norm, vz / norm)
            if any(abs(direction[0] - x) < 0.01 and abs(direction[1] - z) < 0.01
                   for x, z in directions):
                return
            directions.append(direction)

        add_direction(float(target[0]) - float(boss[0]),
                      float(target[2]) - float(boss[2]))
        add_direction(float(boss[0]) - float(player[0]),
                      float(boss[2]) - float(player[2]))
        add_direction(float(player[0]) - float(boss[0]),
                      float(player[2]) - float(boss[2]))
        for base in list(directions[:2]):
            add_direction(-base[1], base[0])
            add_direction(base[1], -base[0])
        if not directions:
            return target, pull, length
        for ux, uz in directions:
            for distance_from_boss in (
                self.ESCAPE_STANDOFF_TARGET,
                self.ESCAPE_STANDOFF_MIN,
                self.ESCAPE_STANDOFF_MAX,
            ):
                point = (
                    float(boss[0]) + ux * distance_from_boss,
                    float(player[1]),
                    float(boss[2]) + uz * distance_from_boss,
                )
                teleport_length = self.distance(player, point)
                if teleport_length > self.MAX_TELEPORT_DISTANCE + 1e-6:
                    continue
                if not self.safe(point):
                    continue
                if self._landing_reachable(point) is False:
                    continue
                try:
                    candidate_pull = self.pull_target(
                        point,
                        rectangle_sources=rectangle_sources,
                        circle_center=circle_center,
                    )
                except RuntimeError:
                    continue
                if not self.pull_path_safe(point, candidate_pull):
                    continue
                self.host._log(
                    "副本躲避",
                    f"落点外推：距 BOSS {distance_from_boss:.1f}m，"
                    f"瞬移 {teleport_length:.2f}m",
                )
                return point, candidate_pull, teleport_length
        return target, pull, length

    def escape(self, player: Any, covering: list[tuple], now: float) -> bool | None:
        if self.origin is None:
            self.origin = tuple(player)
        self._check_arena_reference(player)
        zones = [item[2] for item in covering]
        has_large_circle = any(self._is_limu_large_circle(zone) for zone in zones)
        # 牵引期间渲染坐标可能短暂回弹。若上一次落点及整条牵引路径仍
        # 避开所有最新预警，继续牵引，不能反复瞬移重置真身迁移。
        actual_landing = getattr(self.run, "dodge_pull_origin", None)
        landing = (actual_landing if isinstance(actual_landing, (tuple, list))
                   else getattr(self.run, "dodge_landing_target", None))
        pull = getattr(self.run, "step_out_target", None)
        pull_confirmed = getattr(self.run, "pull_confirmed_at", None) is not None
        # 大圆牵引已实际起步后又贴回圈边，应按当前位置补躲，不能只看旧规划。
        circle_reentry = any(self._is_limu_large_circle(zone) for zone in zones) and (
            pull_confirmed or (isinstance(landing, (tuple, list))
                               and self.distance(player, landing) > self.PULL_LANDING_LIMIT))
        if (getattr(self.run, "stage", None) == "dodge_pull" and not circle_reentry
                and isinstance(landing, (tuple, list)) and isinstance(pull, (tuple, list))
                and (self.distance(player, landing) <= 2.0 or pull_confirmed)
                and self.safe(landing) and self.pull_path_safe(landing, pull)):
            return False
        # 只对这组有较长读条的技能留一个短观察窗口；不会阻塞主循环。
        # 重叠预警、已经出现的特效和接近命中的技能一律立即躲避。
        if (len(zones) == 1 and zones[0].get("cast_zone")
                and zones[0].get("skill_id") in self.FAN_LIANG_SKILLS
                and not zones[0].get("dungeon_escaped_at")):
            ready_at = max(float(z.get("first_seen") or now) + self.CAST_REACTION_DELAY for z in zones)
            deadline = min(float(z.get("hit_at") or now) - self.CAST_REACTION_DEADLINE for z in zones)
            if now < min(ready_at, deadline):
                return
        capture_folder = None
        if self.capture is not None:
            try:
                capture_folder = self.capture.record(zones, player, now)
            except Exception:
                pass

        def note(event: str, **fields: Any) -> None:
            if capture_folder is not None:
                self.capture.note(capture_folder, event, **fields)
            collect = getattr(self.host, "_combat_event", None)
            if callable(collect):
                collect(event, capture_folder=str(capture_folder) if capture_folder else None, **fields)
        rectangle_sources = tuple(z["source_position"] for z in zones
                                  if z.get("shape") == "rect" and z.get("source_position") is not None
                                  and z.get("skill_id") != self.FAN_LIANG_RECT)
        circle_center = next((z["_center"] for z in zones if self._is_limu_large_circle(z)), None)
        angles = [i * math.tau / 32 for i in range(32)]
        for zone in zones:
            if self._is_limu_large_circle(zone):
                center = zone["_center"]
                # 直接沿 BOSS 圈心到玩家的径向向外，求刚好到安全半径的落点；
                # 7m 是落点距圈心的距离，绝不是从玩家当前位置再飞 7m。
                angles.append(math.atan2(player[2] - center[2], player[0] - center[0]))
            if zone.get("shape") == "fan" and zone.get("verified_fan_axis"):
                axis = zone["verified_fan_axis"]
                angle = math.atan2(axis[1], axis[0])
                half = math.radians(float(zone.get("verified_fan_half_angle_deg") or 0.0))
                # 两条扇形边界及其外侧法线：侧面出圈通常比径向短得多。
                angles.extend((angle + half, angle - half,
                               angle + half + math.pi / 2, angle - half + math.pi / 2))
                continue
            axis = zone.get("axis") if zone.get("shape") == "rect" else None
            if axis is not None:
                angle = math.atan2(axis[1], axis[0])
                angles.extend((angle + math.pi / 2, angle - math.pi / 2))
                if zone.get("skill_id") == self.FAN_LIANG_RECT:
                    angles.append(angle + math.pi)
        if self.origin is not None and self.distance(player, self.origin) > 0.1:
            angles.append(math.atan2(self.origin[2] - player[2], self.origin[0] - player[0]))
        boss = self._boss_anchor(player)
        if has_large_circle and any(z.get("large_circle_center_verified") for z in zones
                                    if self._is_limu_large_circle(z)):
            # 日志和排序也使用本次施法圈心，不能继续显示出生点的旧距离。
            boss = circle_center
        # 大圈的安全距离可能超过 10m，允许一次跳到圈外，不能停在圈里。
        teleport_limit = self.MAX_TELEPORT_DISTANCE
        if has_large_circle:
            teleport_limit = max(teleport_limit, self.LIMU_LARGE_CIRCLE_SAFE_DISTANCE + 1.0)
        candidates = []
        for angle in angles:
            direction = (math.cos(angle), math.sin(angle))
            need = 0.0
            for item in covering:
                need = max(need, self._exit_distance(player, direction, item[2]["_center"], item[2]))
            if not math.isfinite(need):
                continue
            # 沿方向逐步检查技能和碰撞范围。
            target = None
            length = need + self.EXIT_EXTRA
            while length <= teleport_limit:
                point = (player[0] + direction[0] * length, player[1],
                         player[2] + direction[1] * length)
                if self.safe(point):
                    target = point
                    break
                length += 0.15
            if target is None:
                continue
            if any(self.distance(target, src) < self.distance(player, src) - 0.05
                   for src in rectangle_sources):
                continue
            try:
                pull = self.pull_target(target, rectangle_sources=rectangle_sources, circle_center=circle_center)
            except RuntimeError:
                continue
            # 落点既要在所有技能外，又要尽量靠近 BOSS，保证牵引后能打到。
            boss_distance = self.distance(target, boss) if boss is not None else 0.0
            candidates.append((boss_distance, length, target, pull))
        if not candidates:
            note("no_geometric_landing", player=player, bounds=self.bounds, bounds_trusted=self._bounds_trusted)
            raise RuntimeError("躲技能瞬移未找到同时出圈且可牵引的几何落点")
        # 只为「最短出圈」附近的方向保留候选：为了贴近 BOSS 从圆心对侧
        # 穿出去会让小圆圈瞬移飞成两三倍距离。
        shortest = min(item[1] for item in candidates)
        pool = [item for item in candidates
                if item[1] <= shortest + self.TELEPORT_OVERSHOOT]
        ordered = sorted(pool,
                         key=lambda item: (round((item[1] - shortest) / 0.05) if self.grid is not None and self._grid_trusted
                                           else round(item[1] - shortest, 6),
                                           -self._open_space(item[2]),
                                           (1 if self._escape_side % 2 else -1) *
                                           (item[2][0] - player[0]), item[0]))
        chosen = None
        unknown = None
        rejected = 0
        probes = []
        deadline = time.monotonic() + 0.8
        verify_route = self.verify_pull_navigation
        for index, candidate in enumerate(ordered[:10]):
            if time.monotonic() >= deadline:
                break
            verdict = self._landing_reachable(candidate[2])
            probe = {"target": candidate[2], "landing_reachable": verdict}
            probes.append(probe)
            if verdict is None:
                unknown = unknown or candidate
                continue
            if not verdict:
                rejected += 1
                continue
            landing_point, pull_point = candidate[2:4]
            pull_options = {}
            if verify_route:
                def route_ok(route: list[tuple[float, float]]) -> bool:
                    return self._pull_route_safe(landing_point, pull_point, route, self.PULL_DISTANCE + 0.5)

                pull_options["route_ok"] = route_ok
            pull_verdict = self._landing_reachable(pull_point, start=landing_point, **pull_options)
            if pull_verdict is False and time.monotonic() < deadline:
                try:
                    alternate = self.pull_target(landing_point, tried=[pull_point],
                                                 rectangle_sources=rectangle_sources,
                                                 circle_center=circle_center, check_navigation=True)
                    candidate = (*candidate[:3], alternate)
                    pull_point = alternate
                    pull_verdict = True
                except RuntimeError:
                    pass
            probe.update(pull=candidate[3], pull_reachable=pull_verdict)
            if pull_verdict is None:
                unknown = unknown or candidate
                continue
            if pull_verdict is True:
                chosen = candidate
                if rejected:
                    self.host._log("副本躲避", f"已有候选落点或牵引路径被导航拒绝，"
                                               f"已改用候选 {index + 1}/{len(ordered)} 的出圈方向")
                break
            rejected += 1
        if chosen is None and unknown is not None and self.grid is not None and self._grid_trusted:
            # 导航暂不可用时，只使用通过可信碰撞格及技能几何的候选。
            chosen = unknown
            self.host._log("副本躲避", f"导航暂不可用，采用几何安全落点（已拒绝 {rejected} 个不可达候选）")
        if chosen is None:
            note("no_reachable_landing", player=player, bounds=self.bounds, bounds_trusted=self._bounds_trusted,
                 shortest=shortest, candidates=len(ordered), rejected=rejected, probes=probes)
            raise RuntimeError(f"躲技能瞬移无法确认安全落点及牵引路径可通行"
                               f"（{len(ordered)} 个近距候选，导航拒绝 {rejected} 个）")
        _, length, target, pull = chosen
        if (not has_large_circle
                and any(int(z.get("skill_id") or 0) in self.LIMU_SKILLS for z in zones)):
            target, pull, length = self._standoff_landing(
                player, target, pull, length, boss, rectangle_sources, circle_center
            )
        self._escape_side += 1
        timing = ", ".join(f"{z.get('skill_id', 0)}距预计命中 {float(z.get('hit_at') or now) - now:.2f}s"
                           for z in zones)
        geometry_note = "; ".join(
            f"类别={self.skill_category(z)}，技能={z.get('skill_id', 0)} {z.get('shape', '?')} "
            f"锚点{z.get('effect_cast_anchor_source') or z.get('cast_origin_source') or ('BOSS施法位置' if z.get('boss_anchored') else '预警位置')} "
            f"{tuple(round(float(v), 2) for v in z['_center'])}"
            + (f" 方向{tuple(round(float(v), 2) for v in z['axis'])}"
               if z.get('shape') == 'rect' and z.get('axis') else "")
            + (f"，单位坐标兜底前移窗口 {z['rect_forward_uncertainty']:g}m"
               if z.get('rect_forward_uncertainty') else "")
            + (f"，{self._geometry_detail(player, z['_center'], z)}" if z.get('shape') == 'fan' else "")
            + ("（方向未知，按圆保守处理）" if z.get('rect_uncertain_axis') else "")
            + (f"，目标出圈半径 {self._circle_radius(z) + 0.5:.1f}m"
               if self._is_limu_large_circle(z) else "")
            for z in zones if z.get('_center') is not None)
        self.host._log("副本躲避", f"技能几何：{geometry_note}")
        boss_note = f"距 BOSS {self.distance(target, boss):.2f}m" if boss is not None else "BOSS 位置未知"
        note("teleport_plan", player=player, target=target, pull=pull, bounds=self.bounds,
             bounds_trusted=self._bounds_trusted, grid_trusted=self.grid is not None and self._grid_trusted,
             navigation="static_grid" if chosen is unknown else "client", rejected=rejected, probes=probes,
             large_circle_center=circle_center,
             large_circle_landing_distance=(self.distance(target, circle_center)
                                            if circle_center is not None else None),
             large_circle_exit_radius=next((self._circle_radius(z) + 0.5 for z in zones
                                            if self._is_limu_large_circle(z)), None))
        self.host._log("副本躲避", f"瞬移落点 {tuple(round(v, 2) for v in target)}，"
                       f"瞬移 {length:.2f}m，{boss_note}，"
                       f"牵引终点距战斗原点 {self.distance(pull, self.origin):.2f}m；{timing}")
        try:
            self.run.teleport_pull(self.host, target, pull, now, rectangle_sources=rectangle_sources,
                                   circle_center=circle_center)
        except RuntimeError as exc:
            note("teleport_failed", reason=str(exc), actual=getattr(self.host, "_position", None))
            raise
        note("pull_started", actual=getattr(self.host, "_position", None),
             pull=getattr(self.run, "step_out_target", None))
        # 同一次施法只瞬移一次：读条圈与随后的特效圈共用这个标记。
        for zone in zones:
            zone["dungeon_escaped_at"] = now
        self._remember_escape(zones, now)
