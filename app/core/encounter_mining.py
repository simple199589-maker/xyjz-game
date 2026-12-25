"""巡图遇矿：只临时处理一块已加载的空闲矿，沿用野矿的交互确认。"""
import math
import time

from app.core.mining import (MINING_INTERACT_DISTANCE, MiningRun, clear_mine_neighborhood,
                             distance, valid_position)
from app.core.mining_io import SessionMiningIO
from tools.live_combat import parsed_entities
from tools.mining_catalog import load_settings


def mine_abandon_reason(state, mine, frame, now):
    """说明派发前的哪项条件失效，避免把瞬时读失败都笼统报成有人占用。"""
    if state == "other":
        return "矿点已被其他玩家占用"
    if state == "unknown":
        detail = frame.get("observation_error") or "等待重新读取"
        return f"矿物占用状态无法确认（{detail}）"
    snapshot = frame.get("snapshot")
    if not mine:
        observed = getattr(snapshot, "observed_at", 0.0)
        if (not snapshot or not getattr(snapshot, "observation_complete", False)
                or not math.isfinite(observed) or abs(now - observed) > 1.0):
            return "场景快照尚不完整，目标矿暂未出现"
        return "目标矿已从完整场景快照中消失"
    if state != "free":
        return f"矿物当前状态为 {state}，不能确认空闲"
    return "矿点 3 米内出现其他玩家，或周围状态无法确认"


class EncounterMiningRun(MiningRun):
    """固定真实单位 ID；一次结束就归还挂机，不选第二点、不读取历史点。"""

    # 巡图挂机遇矿：采集状态一结束（正常完成/被攻击/被击杀/走开）立即结束并恢复打怪，不等入包确认。
    COLLECTION_CONFIRM_SECONDS = 0.0
    # 采集中只等采集状态结束信号，不用两分钟观察上限把正在挖的矿打断。
    COLLECTION_TIMEOUT_WHILE_COLLECTING = False

    def skip(self, io, reason, counter=None, *, halt=True):
        if counter:
            self.counters[counter] += 1
        if counter == "completed":
            reason = "采集完成并确认矿物入包，恢复打怪"
        elif reason == "采集结束，未确认矿物入包":
            reason = "采集已结束或中断（未确认入包），恢复打怪"
        else:
            reason = reason.replace("前往下一点", "恢复打怪").replace("本轮跳过", "恢复打怪")
        if halt:
            io.halt()
        self.stop(reason)

    def stop(self, message="已取消遇矿挖矿"):
        super().stop(message.replace("巡矿", "遇矿挖矿"))

    def tick(self, io, now):
        frame = io.frame(now)
        if not frame:
            self.skip(io, "场景不可确认，结束本次遇矿挖矿")
        elif (frame["scene"] != self.scene or frame["map_id"] != self.map_id
              or frame["hero_id"] != self.hero_id or frame["line"] != self.last_line
              or not frame["alive"] or frame.get("guard")):
            # 切图/复活/外部导航接管后，不能向新场景派发旧目标的停步。
            self.stop("角色、场景或导航状态变化，结束本次遇矿挖矿")
        else:
            state, collecting, mine = io.observe(self.target, frame)
            if (self.request_at is not None and now - self.request_at >= 120.0
                    and not (collecting and self.saw_collecting)):
                self.skip(io, "采集观察超时，恢复打怪")
            elif self.request_at is None and not collecting and now - self.started_at >= 25.0:
                self.skip(io, "接近矿点超时，恢复打怪")
            elif not collecting and not self.saw_collecting and (
                    (self.request_at is None and (state != "free" or not mine
                        or not clear_mine_neighborhood(frame, mine, now)))
                    or (self.request_at is not None and not self.confirm_attempted
                        and state == "free" and mine
                        and not clear_mine_neighborhood(frame, mine, now))):
                reason = mine_abandon_reason(state, mine, frame, now)
                self.skip(io, f"{reason}，放弃本次矿点并恢复打怪")
            else:
                # 复用已有的停步/下马/派发一次/弹窗一次/采集及入包回读。
                super().tick(io, now)
        if not self.active:
            io.halt()
            self.publish(io)


class EncounterMiningIO(SessionMiningIO):
    def __init__(self, host, owner):
        super().__init__(host)
        self.owner = owner
        self.cached_at = None
        self.cached_frame = None

    def may_dispatch(self):
        return bool(self.run and self.run.active and self.owner.run is self.run
                    and self.host._farm_encounter_mining_allowed())

    def log(self, message):
        self.host._log("遇矿挖矿", message)

    def publish(self, data):
        self.log(f"{data['stage']}：{data['message']}")

    def frame(self, now):
        if self.cached_at != now:
            self.cached_at = now
            self.cached_frame = super().frame(now)
        return self.cached_frame

    def observe(self, point, frame):
        mine = None
        if point:
            for _, fields in parsed_entities(frame["snapshot"].entities):
                if (fields.get("unit_id") == point["unit_id"]
                        and fields.get("unit_address") == point["unit_address"]
                        and fields.get("config_id") == point["config_id"]
                        and fields.get("config_type") == 6
                        and not fields.get("is_dead") and not fields.get("is_disposed")
                        and valid_position(fields.get("position"))):
                    mine = fields
                    break
        state, collecting = self.reader.status(frame["scene"], frame["hero"], mine)
        frame["observation_error"] = self.reader.last_error
        return state, collecting, mine

    def points(self, map_id, names):
        return []

    def visible_points(self, frame):
        return []

    def halt(self, *, force=False):
        h, run = self.host, self.run
        if (not run or h._scene_address != run.scene or h._farm_death_active
                or h._watch_guard_mode in ("near", "question")
                or (h._task_runner is not None and h._task_runner.is_running())
                or (h._dungeon is not None and h._dungeon.active)
                or (h._mining is not None and h._mining.active)
                or h._farm_line_switch_pending
                or (h._farm_dodge is not None and (h._farm_dodge.active or h._farm_dodge.casting))):
            self.invalidate_route()
            self.motion_active = False
            return
        # 收尾时 run 可能已停止；仅撤销自己发出的移动，仍尊重导航锁。
        if self.motion_active or force:
            super().halt(force=True)

    def counter(self, frame, now):
        if super().counter(frame, now):
            # 反击已经取得控制，收尾不再停步打断反击。
            self.motion_active = False
            self.run.stop("反击优先，恢复挂机处理")
            return True
        return False

    def _dispatch_frame(self, now):
        # 下马/寻路可能耗时；交互及弹窗确认前重新读取玩家和矿物。
        self.cached_at = None
        frame = self.frame(now)
        if (not frame or frame["scene"] != self.run.scene
                or frame["map_id"] != self.run.map_id or not frame["alive"]
                or frame["hero_id"] != self.run.hero_id or frame["line"] != self.run.last_line
                or frame.get("guard")):
            return None, None
        state, collecting, mine = self.observe(self.run.target, frame)
        if (state != "free" or collecting or not mine
                or distance(frame["position"], mine["position"]) > MINING_INTERACT_DISTANCE
                or not clear_mine_neighborhood(frame, mine, now)):
            return None, None
        return frame, mine

    def start(self, frame, mine):
        import time
        current, exact = self._dispatch_frame(time.monotonic())
        if not current:
            return {"dispatched": False, "reason": "点击前矿点或周围玩家状态变化"}
        return super().start(current, exact)

    def confirm(self, frame, mine):
        import time
        current, exact = self._dispatch_frame(time.monotonic())
        if not current:
            return {"dispatched": False, "reason": "确认前矿点或周围玩家状态变化"}
        return super().confirm(current, exact)


class EncounterMining:
    def __init__(self, host):
        self.host = host
        self.io = EncounterMiningIO(host, self)
        self.run = None
        self.scan_at = 0.0
        self.cooldowns = {}
        self.warned_no_names = False
        self.last_now = 0.0

    def cancel(self, reason):
        if self.run is not None:
            run = self.run
            try:
                self.io.halt()
            finally:
                run.stop(reason)
                run.publish(self.io)
                started = getattr(run, "started_at", None)
                now = self.last_now if self.last_now >= (started or 0.0) else time.monotonic()
                elapsed = max(0.0, float(now) - float(started)) if started is not None else 0.0
                completed = int((run.counters or {}).get("completed") or 0)
                message = f"结束挖矿：{run.message}；用时 {elapsed:.1f} 秒，确认入包 {completed} 次"
                self.io.log(message)
                # 操作日志/面板「操作日志」也要能直接看到开始与结束，不只写详细诊断日志。
                self.host._emit("result", {"ok": True, "action": "遇矿挖矿", "message": message})
                self.run = self.io.run = None
                self.host._reset_encounter_farm_routes()

    def tick(self, now):
        self.last_now = float(now)
        if self.run is None:
            if now < self.scan_at:
                return False
            self.scan_at = now + 0.5
            frame = self.io.frame(now)
            if not frame or not frame["alive"] or frame.get("guard") or frame["bag_free"] <= 0:
                return False
            names = set(load_settings()["names"])
            if not names:
                if not self.warned_no_names:
                    self.warned_no_names = True
                    self.io.log("野矿配置未选择矿物品类，遇矿挖矿暂不触发")
                return False
            self.warned_no_names = False
            if not self.host._farm_encounter_mining_can_start(frame, now):
                return False
            self.cooldowns = {key: until for key, until in self.cooldowns.items() if until > now}
            candidates = []
            for _, mine in parsed_entities(frame["snapshot"].entities):
                name = self.io.by_config.get(mine.get("config_id"))
                if (mine.get("config_type") != 6 or not name or name not in names
                        or not mine.get("unit_address")
                        or not mine.get("unit_id") or mine.get("is_dead") or mine.get("is_disposed")
                        or not valid_position(mine.get("position"))
                        or distance(frame["position"], mine["position"]) > 30.0):
                    continue
                key = (frame["scene"], frame["hero_id"], frame["line"], mine["unit_id"])
                if key in self.cooldowns or not clear_mine_neighborhood(frame, mine, now):
                    continue
                state, collecting = self.io.reader.status(frame["scene"], frame["hero"], mine)
                if collecting:
                    return True  # 已有手动采集，不能用挂机移动打断。
                if state == "free":
                    candidates.append((distance(frame["position"], mine["position"]), key, name, mine))
            if not candidates:
                return False
            _, key, name, mine = min(candidates, key=lambda item: item[0])
            # 先记退避再接管；异常/超时不能让同一块矿不断打断打怪。
            self.cooldowns[key] = now + 60.0
            run = EncounterMiningRun(frame["map_id"], (name,))
            run.scene, run.hero_id, run.last_line = frame["scene"], frame["hero_id"], frame["line"]
            run.started_at = now
            run.target = dict(mine, name=name, key=(name, *mine["position"]))
            run.target_live = True
            self.run = self.io.run = run
            # 不关闭挂机，只释放它的攻击和移动；巡图目的地仍保留。
            h = self.host
            h._farm_action(h._bridge.pause_auto_attack, scene_address=frame["scene"], timeout=1.0)
            self.io.halt(force=True)
            h._reset_encounter_farm_routes()
            if h._farm_dodge is not None:
                h._farm_dodge.set_enabled(False)
            mine_pos = mine["position"]
            message = (f"开始挖矿：{name}（{mine['unit_id']}），地图={frame['map_id']} 分线={frame['line']} "
                       f"坐标=({float(mine_pos[0]):.3f},{float(mine_pos[1]):.3f},{float(mine_pos[2]):.3f})，"
                       f"距角色 {distance(frame['position'], mine_pos):.1f}m，"
                       f"暂停打怪前往矿点（矿旁 3 米无人）")
            self.io.log(message)
            self.host._emit("result", {"ok": True, "action": "遇矿挖矿", "message": message})
        self.run.tick(self.io, now)
        if not self.run.active:
            self.cancel(self.run.message)
            self.scan_at = now + 2.0
        return True
