"""奇遇宝藏清场后的单次交互，不启动野矿巡逻，也不以矿物数量判定奖励。"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from app.core.mining import MINING_INTERACT_DISTANCE, distance
from tools.guaji_items import bag_item_counts_strict
from tools.live_combat import parsed_entities
from tools.mining_runtime import CollectionReader


# UnitConfigData：奇遇宝藏大 boss（一区、二区）宝箱。
CHEST_CONFIGS = {810401, 810402}


def nearby_chest(rows, point):
    candidates = []
    for _, unit in rows:
        pos = unit.get("position")
        if (unit.get("config_type") == 6 and unit.get("config_id") in CHEST_CONFIGS
                and unit.get("unit_id") and unit.get("unit_address")
                and not unit.get("is_dead") and not unit.get("is_disposed")
                and pos and len(pos) == 3 and math.dist(pos, point) <= 3.0):
            candidates.append(unit)
    return min(candidates, key=lambda u: distance(u["position"], point), default=None)


@dataclass
class DungeonChest:
    reader: CollectionReader | None = None
    reached_marker: bool = False
    requested_at: float | None = None
    unit: dict[str, Any] | None = None
    confirm_pending: bool = False
    dispatched: bool = False
    next_bag_check: float = 0.0
    saw_collecting: bool = False
    missing_at: float | None = None
    before: dict[int, int] | None = None

    def tick(self, run, host, now: float) -> bool:
        def report(message):
            if message != run.status:
                run.publish(host, message)

        def allowed():
            return (run.active and host._dungeon is run and not host._stop.is_set()
                    and host._scene_address == run.scene and host.current_map_id() == 1631)

        if not allowed():
            return False
        if self.requested_at is None and now - run.stage_at > 45:
            run.finish(host, f"宝箱尚未采集，不退本，请手动检查：{run.status}")
            return False
        if self.requested_at is not None and now - self.requested_at > 120:
            run.finish(host, "宝箱采集结果未确认，不重复点击、不退本，请手动检查")
            return False
        marker = run.point["position"]
        if not self.reached_marker:
            if not self.walk(run, host, marker, now, 0.6):
                return False
            self.reached_marker = True
        snap = host._read_farm_snapshot()
        if not snap or snap.scene_address != run.scene or not allowed() or not snap.observer_address:
            self.missing_at = None
            return False
        hero = snap.observer_address
        rows = parsed_entities(snap.entities)
        chest = nearby_chest(rows, marker)
        if self.unit is None and not chest:
            report("已到宝箱点，等待奇遇宝箱出现，不退本")
            return False
        if self.reader is None:
            self.reader = CollectionReader(host._pm, host._bridge)
        if self.unit and chest and any(chest[k] != self.unit[k] for k in ("unit_id", "unit_address", "config_id")):
            run.finish(host, "采集期间宝箱已更换，未确认原宝箱结果，不退本")
            return False
        state, collecting = self.reader.status(run.scene, hero, chest)
        if state == "unknown":
            self.missing_at = None
            report(f"宝箱状态待确认，不退本：{self.reader.last_error}")
            return False
        if collecting:
            self.missing_at = None
            if state == "self":
                self.unit = chest
                self.saw_collecting = True
                self.confirm_pending = False
                if self.requested_at is None:
                    self.requested_at = now
            report("宝箱采集中，等待采集结束" if self.saw_collecting else "等待当前采集结束")
            return False
        if self.requested_at is not None:
            if not chest:
                # 快照缺项、离开交互位置或仅收到点击回执都不能证明已开箱。
                if (not snap.observation_complete or len(rows) != len(snap.entities)
                        or distance(host._position, self.unit["position"]) > 2.0):
                    self.missing_at = None
                    return False
                if self.missing_at is None:
                    self.missing_at = snap.observed_at
                elif snap.observed_at - self.missing_at >= 0.5:
                    if self.saw_collecting or (self.dispatched and self.reward_received(host, run.scene, now)):
                        return True
                report("等待确认宝箱消失和采集结果，不退本")
                return False
            self.missing_at = None
            if self.saw_collecting:
                # 若客户端仍保留箱子模型，要有额外入包证据，避免把读条中断当完成。
                if state == "free" and self.reward_received(host, run.scene, now):
                    return True
                report("宝箱采集已结束，等待箱子消失或奖励入包，不退本")
                return False
            if now - self.requested_at >= 12:
                run.finish(host, "宝箱采集未开始，不重复点击、不退本，请检查采集提示")
            elif self.confirm_pending and state == "free" and distance(host._position, chest["position"]) <= MINING_INTERACT_DISTANCE:
                self.confirm_pending = False
                response = self.reader.confirm(run.scene, chest, may_dispatch=allowed)
                if response.get("pending") and response.get("dispatched") is False:
                    self.confirm_pending = True
                elif response.get("dispatched") is True:
                    self.dispatched = True
                    report("已确认宝箱采集弹窗，等待采集开始")
                else:
                    report(f"宝箱确认未收到成功回执，仅观察：{response.get('reason')}")
            return False
        if state != "free":
            report("宝箱暂不可采集，等待可用")
            return False
        pos = chest["position"]
        if distance(host._position, pos) > MINING_INTERACT_DISTANCE:
            report("已到宝箱点，靠近实际宝箱至采集范围")
            self.walk(run, host, pos, now, 1.0)
            return False
        if run.travel_state:
            host._stop_dungeon_travel(run.scene)
            run.travel_state.clear()
            host._release_dungeon_nav()
            return False
        if self.before is None:
            self.before = self.items(host, run.scene)
        # 在调用前标记，回执丢失时只观察，不重复提交。
        self.unit, self.requested_at = chest, now
        response = self.reader.start(run.scene, hero, chest, may_dispatch=allowed)
        if response.get("panel_ready") or response.get("dispatched") is True:
            self.dispatched = response.get("dispatched") is True
            self.confirm_pending = True
            report(f"已触发宝箱采集（{chest['config_id']}），等待弹窗或采集状态")
        elif response.get("dispatched") is False:
            self.unit = self.requested_at = None
            report(f"宝箱采集尚未派发，等待交互：{response.get('reason')}")
        else:
            report("宝箱采集回执不明，仅观察采集结果，不重复点击")
        return False

    @staticmethod
    def walk(run, host, target, now, radius):
        if distance(host._position, target) > radius:
            result = host._dungeon_path_step(target, run.travel_state, now=now, stop_distance=radius)
            if result.get("failed"):
                run.hold(host, "前往宝箱受阻，重新寻路，不退本", now)
            return False
        if run.travel_state.get("waypoint") is not None:
            host._stop_dungeon_travel(run.scene)
        run.travel_state.clear()
        host._release_dungeon_nav()
        return True

    @staticmethod
    def items(host, scene):
        try:
            return bag_item_counts_strict(host._pm, scene)
        except (RuntimeError, ValueError, OSError):
            return None

    def reward_received(self, host, scene, now):
        if self.before is None or now < self.next_bag_check or now - self.requested_at > 30:
            return False
        self.next_bag_check = now + 1.0
        after = self.items(host, scene)
        return bool(after and any(n > self.before.get(k, 0) for k, n in after.items()))
