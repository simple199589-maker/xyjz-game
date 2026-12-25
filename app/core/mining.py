"""野矿状态机。游戏读写由适配器承担，状态可离线验证。"""
import math
from dataclasses import dataclass, field

from tools.line_switch import DEFAULT_LINE_MAX, DEFAULT_LINE_MIN, LineSwitch
from tools.mining_catalog import validate_settings
from tools.scene_search import SceneSearch

# 30 米内优先行进中复查；靠近时若仍缺有效证据，再停下来核对。
EMPTY_CHECK_DISTANCE = 8.0
EMPTY_CONFIRM_SECONDS = 0.6
POINT_REFRESH_SECONDS = 1.0
# 行进中选历史点：优先前方 ±60° 内方向最顺路的点（每 10° 一档，再比距离），
# 避免不断横切到侧前方的近点而左右折返。
FORWARD_COS = 0.5
# 2.44 米处的实测挖掘被游戏拒绝，留出停步和同步余量。
MINING_INTERACT_DISTANCE = 1.5
MINING_STOP_DISTANCE = 0.7


def distance(a, b):
    return math.hypot(a[0] - b[0], a[2] - b[2])


# 与遇矿挖矿共用的“矿旁无人”判定半径。独立野矿同样不得凑到别人身边开挖。
MINE_NEIGHBORHOOD_DISTANCE = 3.0


def valid_position(value):
    return (isinstance(value, (tuple, list)) and len(value) == 3
            and all(isinstance(v, (int, float)) and math.isfinite(v) for v in value))


def mine_neighborhood_state(frame, mine, now):
    """矿点周围 3 米内是否有其他玩家：``clear`` / ``blocked`` / ``unknown``。

    只有完整、新鲜、同场景的快照才能证明无人；自己不算，队友和死亡玩家也算
    其他人。观测不完整或读不出某个单位的位置时返回 ``unknown``，调用方不得
    把未知当成空地。
    """
    from tools.live_combat import is_player_unit, parsed_entities

    snap = frame.get("snapshot")
    observed = getattr(snap, "observed_at", 0.0)
    if (snap is None or not getattr(snap, "observation_complete", False)
            or snap.scene_address != frame["scene"] or not math.isfinite(observed)
            or abs(now - observed) > 1.0 or not valid_position(mine.get("position"))
            or getattr(snap, "entities", None) is None):
        return "unknown"
    rows = parsed_entities(snap.entities)
    # 解析失败的单位不能被悄悄当成“没有其他玩家”。
    if len(rows) != len(snap.entities):
        return "unknown"
    for _, fields in rows:
        if not fields.get("unit_id") or "config_type" not in fields:
            return "unknown"
        if fields["unit_id"] == frame["hero_id"] or fields.get("is_disposed"):
            continue
        if is_player_unit(fields):
            pos = fields.get("position")
            if not valid_position(pos):
                return "unknown"
            if distance(pos, mine["position"]) <= MINE_NEIGHBORHOOD_DISTANCE:
                return "blocked"
    return "clear"


def clear_mine_neighborhood(frame, mine, now):
    """完整新快照才能证明无人；自己不算，队友和死亡玩家也算其他人。"""
    return mine_neighborhood_state(frame, mine, now) == "clear"


@dataclass
class MiningRun:
    # 采集状态结束后等待矿物入包回读的最长时间；0 表示一旦结束立即处理。
    COLLECTION_CONFIRM_SECONDS = 3.0
    # 独立野矿仍保留两分钟观察上限；遇矿挖矿覆盖为 False，采集中只等采集状态结束。
    COLLECTION_TIMEOUT_WHILE_COLLECTING = True

    map_id: int
    names: tuple[str, ...]
    line_auto: bool = False
    interval_min: float = 120.0
    line_max: int = DEFAULT_LINE_MAX
    active: bool = True
    stage: str = "选点"
    message: str = "准备巡矿"
    target: dict | None = None
    visited: set = field(default_factory=set)
    counters: dict = field(default_factory=lambda: dict(completed=0, occupied=0, empty=0, path_failed=0))
    line_switch: LineSwitch = field(default_factory=LineSwitch)
    next_line_at: float = 0.0
    wait_until: float = 0.0
    request_at: float | None = None
    request_mine: dict | None = None
    confirm_attempted: bool = False
    confirm_at: float | None = None
    interaction_wait_since: float | None = None
    saw_collecting: bool = False
    harvest_before: int = 0
    scene: int = 0
    hero_id: int = 0
    last_line: int = 0
    suspended: bool = False
    collection_ended_at: float | None = None
    empty_since: float | None = None
    empty_observed_at: float | None = None
    unknown_since: float | None = None
    heading: tuple[float, float] | None = None
    last_position: tuple[float, float] | None = None
    target_live: bool = False
    search: SceneSearch = field(default_factory=SceneSearch)
    point_searches: dict = field(default_factory=dict)
    known_points: list | None = None
    points_refresh_at: float = 0.0
    _last_status: tuple | None = None

    def __post_init__(self):
        settings = validate_settings(self.names, self.line_auto, self.interval_min, self.line_max)
        self.names = settings["names"]
        self.interval_min = settings["interval_min"]
        self.line_max = settings["line_max"]
        self.line_switch.line_min = DEFAULT_LINE_MIN
        self.line_switch.line_max = self.line_max
        if not self.names:
            raise ValueError("请至少选择一种矿物")

    def publish(self, io, line=0):
        data = {"active": self.active, "stage": self.stage, "message": self.message,
                "map_id": self.map_id, "line": line or self.last_line,
                "target": self.target, **self.counters}
        signature = (self.active, self.stage, self.message, data["line"],
                     str(self.target), tuple(self.counters.values()))
        if signature != self._last_status:
            self._last_status = signature
            io.publish(data)

    def stop(self, message="已手动停止"):
        self.active, self.stage, self.message = False, "已停止", message

    def was_visited(self, point):
        return any(key[0] == point["name"] and distance(key[1:], point["position"]) <= 3.0
                   for key in self.visited)

    def reset_searches(self):
        self.search.reset()
        self.point_searches.clear()

    def scan_other_points(self, io, frame, points, visible, now):
        """沿路同时复查旁路历史点，不为逐个确认空点改变当前路线。"""
        candidates = [p for p in points if not self.was_visited(p)
                      and (not self.target or p['name'] != self.target['name']
                           or distance(p['position'], self.target['position']) > 3.0)]
        keys = {p['key'] for p in candidates}
        self.point_searches = {key: probe for key, probe in self.point_searches.items() if key in keys}
        player = (frame['position'][0], frame['position'][2])
        for point in candidates:
            if self.was_visited(point):
                self.point_searches.pop(point['key'], None)
                continue
            present = any(p['name'] == point['name']
                          and distance(p['position'], point['position']) <= 3.0 for p in visible)
            probe = self.point_searches.setdefault(point['key'], SceneSearch())
            position = point['position']
            if probe.missing((self.map_id, frame['line'], point['key']), [(position[0], position[2])],
                             player, frame.get('snapshot'), now, present=present):
                self.visited.add(point['key'])
                self.counters['empty'] += 1
                self.point_searches.pop(point['key'], None)
                io.log(f"沿路确认历史矿点未刷新：{point['name']} {position}，保留当前路线")

    def choose_point(self, available, player_xz, heading):
        """沿行进方向选下一个历史点；返回 (目标点, 是否为前方候选)。"""
        if heading:
            hlen = math.hypot(*heading)
            if hlen >= 0.1:
                forward = []
                for candidate in available:
                    dx = candidate["position"][0] - player_xz[0]
                    dz = candidate["position"][2] - player_xz[1]
                    d = math.hypot(dx, dz)
                    if d < 0.1:
                        continue
                    cosine = (heading[0] * dx + heading[1] * dz) / (hlen * d)
                    if cosine >= FORWARD_COS:
                        angle = math.degrees(math.acos(max(-1.0, min(1.0, cosine))))
                        forward.append((int(angle // 10), d, candidate))
                if forward:
                    # 方向优先、档内就近；只有前方没有候选时才回头选最近点。
                    return min(forward, key=lambda item: (item[0], item[1]))[2], True
        return min(available, key=lambda p: distance(p["position"], (player_xz[0], 0, player_xz[1]))), False

    def skip(self, io, reason, counter=None, *, halt=True):
        if self.target:
            self.visited.add(self.target["key"])
        if counter:
            self.counters[counter] += 1
        if halt:
            io.halt()
        # 提前换点时保留当前移动到下次决策；新目标会替换路线，整轮结束会停步。
        self.target, self.request_at, self.target_live = None, None, False
        self.request_mine, self.confirm_at, self.confirm_attempted = None, None, False
        self.interaction_wait_since = None
        self.saw_collecting = False
        self.collection_ended_at = None
        self.empty_since = self.empty_observed_at = self.unknown_since = None
        self.search.reset()
        self.stage, self.message = "选点", reason

    def wait_unknown(self, io, frame, now):
        self.reset_searches()
        io.halt()
        if self.unknown_since is None:
            self.unknown_since = now
        # 未派发采集的目标持续读不出占用时，安全跳过本点；不把未知当空闲。
        if self.target and self.request_at is None and now - self.unknown_since >= 3.0:
            self.skip(io, "矿物占用持续不可确认，本轮跳过")
        else:
            detail = frame.get("observation_error") or "等待重新读取"
            self.stage, self.message = "暂停", f"采集占用状态不可确认：{detail}"

    def tick(self, io, now):
        if not self.active:
            return
        frame = io.frame(now)
        if not frame:
            self.reset_searches()
            self.empty_since = self.empty_observed_at = None
            io.halt()
            self.stage, self.message = "等待", "等待场景和位置确认"
            self.publish(io)
            return
        if frame["map_id"] != self.map_id:
            self.stop("地图已变化，请重新启动野矿")
            io.halt(force=True)
            self.publish(io)
            return
        if self.hero_id and frame["hero_id"] != self.hero_id:
            self.stop("角色已变化，请重新启动野矿")
            io.halt(force=True)
            self.publish(io)
            return
        self.hero_id = frame["hero_id"]
        line = frame["line"]
        if self.scene and (frame["scene"] != self.scene or (self.last_line and line and line != self.last_line)):
            io.invalidate_route()
            self.target, self.request_at, self.target_live = None, None, False
            self.request_mine, self.confirm_at, self.confirm_attempted = None, None, False
            self.interaction_wait_since = None
            self.visited.clear()
            self.saw_collecting = False
            self.wait_until = 0.0
            self.empty_since = self.empty_observed_at = self.unknown_since = None
            self.reset_searches()
            self.known_points = None
            self.points_refresh_at = 0.0
            self.heading = None
            self.last_position = None
        self.scene, self.last_line = frame["scene"], line
        if not frame["alive"]:
            self.reset_searches()
            io.invalidate_route()
            self.suspended = True
            self.stage, self.message = "等待复活", "角色死亡，等待已开启的复活保障"
            self.publish(io, line)
            return
        if frame.get("guard"):
            self.reset_searches()
            io.halt()
            self.suspended = True
            self.stage, self.message = "暂停", frame["guard"]
            self.publish(io, line)
            return
        if io.counter(frame, now):
            self.reset_searches()
            io.invalidate_route()
            self.suspended = True
            self.stage, self.message = "反击", "暂停采矿，处理当前攻击者"
            self.publish(io, line)
            return
        if self.suspended:
            self.suspended = False
            self.reset_searches()
            self.skip(io, "恢复巡矿，重新检查矿点")
        result = self.line_switch.check(now, line, io.log)
        if result == "confirmed":
            self.reset_searches()
            self.visited.clear()
            self.known_points = None
            self.points_refresh_at = 0.0
            self.target, self.request_at, self.target_live = None, None, False
            self.request_mine, self.confirm_at, self.confirm_attempted = None, None, False
            self.interaction_wait_since = None
            self.wait_until = 0.0
            self.heading = None
            self.last_position = None
            io.invalidate_route()
            self.next_line_at = now + self.interval_min * 60
        elif self.line_switch.exhausted:
            # 本轮随机尝试已全部失败：恢复正常巡矿，等下一轮定时再换线。
            self.line_switch.reset()
            self.next_line_at = now + self.interval_min * 60
        state, collecting, mine = io.observe(self.target, frame)
        if mine:
            self.target_live = True
        if state == "unknown":
            self.wait_unknown(io, frame, now)
            self.publish(io, line)
            return
        self.unknown_since = None
        # 单独开启野矿同样遵守“矿旁无人”：有人站在矿边或正在挖，不靠近、不点击。
        # 行进中每 tick 都重查，别人中途走过来也会立即放弃本点。
        if (self.target is not None and self.request_at is None and state != "other"
                and not collecting
                and mine_neighborhood_state(frame, mine or self.target, now) == "blocked"):
            self.skip(io, "矿点附近有其他玩家，跳过", "occupied")
            self.publish(io, line)
            return
        if self.request_at is not None:
            self.reset_searches()
            self.saw_collecting |= state == "self"
            if collecting:
                self.stage, self.message = "采集中", "等待客户端采集结束"
            elif self.saw_collecting:
                confirmed = frame["harvest"] > self.harvest_before
                if self.collection_ended_at is None:
                    self.collection_ended_at = now
                if confirmed or now - self.collection_ended_at >= self.COLLECTION_CONFIRM_SECONDS:
                    self.skip(io, "采集完成，前往下一点" if confirmed else "采集结束，未确认矿物入包", "completed" if confirmed else None)
                else:
                    self.stage, self.message = "确认入包", "采集已结束，等待矿物入包确认"
            elif state == "other":
                self.skip(io, "矿点已被他人占用，跳过", "occupied")
            elif now - (self.confirm_at if self.confirm_at is not None else self.request_at) >= 10:
                self.stop("采集未开始，已停止巡矿，请查看采矿回执（未重复点击）")
            elif not self.confirm_attempted and self.request_mine:
                # 先记尝试；超时或异常不重发，只有明确尚未出现弹窗才继续观察。
                self.confirm_attempted = True
                response = io.confirm(frame, self.request_mine)
                if response.get("pending") is True and response.get("dispatched") is False:
                    self.confirm_attempted = False
                    self.stage, self.message = "等待弹窗", "已触发附近采集，等待对应挖掘窗口或采集状态"
                elif response.get("dispatched") is True:
                    self.confirm_at = now
                    self.stage, self.message = "等待采集", "已点击挖掘，等待客户端采集状态确认"
                else:
                    detail = "挖掘确认未派发" if response.get('dispatched') is False else "挖掘确认执行结果不明确"
                    self.stop(f"{detail}，已停止巡矿：{response.get('reason') or '回执不可确认'}")
            else:
                self.stage, self.message = "等待采集", "等待采集状态确认，不重复点击"
            # 采集状态有进展可持续等候；单次最长两分钟，异常时暂停而不抢移动。
            if (self.request_at is not None and now - self.request_at >= 120
                    and (self.COLLECTION_TIMEOUT_WHILE_COLLECTING
                         or not (collecting and self.saw_collecting))):
                self.stop("采集超过两分钟未结束，请检查客户端后重新启动")
            self.publish(io, line)
            return
        if collecting:
            self.reset_searches()
            self.stage, self.message = "采集中", "等待现有采集结束，不移动、不重复点击"
            self.publish(io, line)
            return
        if self.line_auto and not self.next_line_at:
            self.next_line_at = now + self.interval_min * 60
        if self.line_switch.target or (self.line_auto and (now >= self.next_line_at or self.line_switch.retry_at)):
            self.reset_searches()
            io.halt()
            if not self.line_switch.target and now >= self.line_switch.retry_at:
                io.switch(self.line_switch, now, line)
            self.stage, self.message = "换线", "等待切线及线路回读确认"
            self.publish(io, line)
            return
        if frame["bag_free"] <= 0:
            self.reset_searches()
            io.halt()
            self.stage, self.message = "背包满", "等待出售保障腾出空间；未腾出前暂停采集"
            self.publish(io, line)
            return
        all_visible = io.visible_points(frame)
        visible = [p for p in all_visible if not self.was_visited(p)]
        # 历史点只提供位置；行进中用完整新快照确认是否刷新。
        if self.known_points is None or now >= self.points_refresh_at:
            self.known_points = io.points(self.map_id, self.names)
            self.points_refresh_at = now + POINT_REFRESH_SECONDS
        points = self.known_points
        player_xz = (frame["position"][0], frame["position"][2])
        if self.last_position is not None:
            dx, dz = player_xz[0] - self.last_position[0], player_xz[1] - self.last_position[1]
            moved = math.hypot(dx, dz)
            if moved >= 0.3:
                self.heading = (dx / moved, dz / moved)
        self.last_position = player_xz
        if visible:
            self.wait_until = 0.0
        if now < self.wait_until:
            self.reset_searches()
            self.stage, self.message = "等待", "本轮已巡完，等待 30 秒再巡"
            self.publish(io, line)
            return
        if self.wait_until:
            self.reset_searches()
            self.wait_until = 0.0
            self.visited.clear()
            self.known_points = None
            self.points_refresh_at = 0.0
            self.heading = None
        self.scan_other_points(io, frame, points, all_visible, now)
        for _ in range(2):
            # 历史点尚未见矿时，随场景加载立即接管真实矿。已经锁定的真实矿
            # 不会因某一帧暂时缺项而改向；消失必须经过连续完整快照确认。
            if visible and (not self.target or not self.target_live):
                nearest = min(visible, key=lambda p: distance(p["position"], frame["position"]))
                self.target, self.target_live = nearest, True
                self.search.reset()
                self.empty_since = self.empty_observed_at = None
                io.invalidate_route()
                state, collecting, mine = io.observe(self.target, frame)
            if not self.target:
                available = [p for p in points if not self.was_visited(p)]
                if not available:
                    io.halt()
                    self.wait_until = now + 30
                    self.stage = "等待"
                    self.message = "当前地图没有所选品类的已知矿点，等待新记录" if not points else "本轮已巡完，等待 30 秒再巡"
                    self.publish(io, line)
                    return
                route = getattr(io, "route", None)
                heading = self.heading
                if route:
                    waypoint = route.get("waypoint")
                    if waypoint:
                        heading = (waypoint[0] - frame["position"][0],
                                   waypoint[1] - frame["position"][2])
                # 优先沿当前行进方向继续扫图；只有前方没有候选时才掉头。
                # 这样连续确认多个历史点为空时不会因为各自更近而反复折返。
                self.target, ahead = self.choose_point(available, player_xz, heading)
                io.log(f"历史选点：角色={player_xz}，目标={self.target['name']}@{self.target['position']}，"
                       f"前方优先={ahead}，参考方向={heading}")
                self.target_live = False
                self.empty_since = self.empty_observed_at = None
                self.search = self.point_searches.pop(self.target['key'], SceneSearch())
                io.invalidate_route()
                state, collecting, mine = io.observe(self.target, frame)
            if state in ("unknown", "other") or not self.target:
                break
            if (self.request_at is None and not collecting and state != "other"
                    and mine_neighborhood_state(frame, mine or self.target, now) == "blocked"):
                state = "crowded"
                break
            target_pos = mine["position"] if mine else self.target["position"]
            if not self.search.missing(
                    (self.map_id, line, self.target["key"]), [(target_pos[0], target_pos[2])],
                    player_xz, frame.get("snapshot"), now, present=bool(mine)):
                break
            label = "已见矿点确认消失" if self.target_live else "确认历史矿点未刷新"
            io.log(f"{label}：{self.target['name']} {target_pos}，前往下一点")
            self.skip(io, f"{label}，前往下一点", "empty", halt=False)
            # 下一候选同一轮接手，不插入停止命令；新点仍需自己的观测。
        else:
            self.publish(io, line)
            return
        if state == "other":
            self.skip(io, "有人正在采矿，直接去下一点", "occupied")
        elif state == "crowded":
            self.skip(io, "矿点附近有其他玩家，跳过", "occupied")
        elif state == "unknown":
            self.wait_unknown(io, frame, now)
        else:
            target_pos = mine["position"] if mine else self.target["position"]
            target_distance = distance(frame["position"], target_pos)
            if not mine and target_distance <= EMPTY_CHECK_DISTANCE:
                io.halt()
                snapshot = frame.get("snapshot")
                observed_at = (getattr(snapshot, "observed_at", 0.0) if snapshot is not None
                               else frame.get("observed_at", now))
                if snapshot is not None and (not getattr(snapshot, "observation_complete", False)
                                            or not math.isfinite(observed_at) or observed_at <= 0
                                            or abs(now - observed_at) > 1.0):
                    self.empty_since = self.empty_observed_at = None
                    detail = getattr(snapshot, "note", "") or "等待新快照"
                    self.stage, self.message = "查点", f"场景快照待确认：{detail}"
                    self.publish(io, line)
                    return
                if self.empty_since is None:
                    self.empty_since, self.empty_observed_at = now, observed_at
                if now - self.empty_since >= EMPTY_CONFIRM_SECONDS and observed_at > self.empty_observed_at:
                    self.skip(io, "近处连续确认矿点未刷新，本轮跳过", "empty")
                else:
                    self.stage, self.message = "查点", "历史点附近未见矿物，等待场景再次确认"
            elif target_distance > MINING_INTERACT_DISTANCE:
                self.interaction_wait_since = None
                self.empty_since = self.empty_observed_at = None
                self.stage, self.message = "赶路", f"前往 {self.target['name']} 矿点"
                if io.move(frame, target_pos, now) == "failed":
                    self.skip(io, "寻路失败，本轮跳过", "path_failed")
            else:
                self.empty_since = self.empty_observed_at = None
                io.halt()
                if io.dismount(frame, now):
                    self.stage, self.message = "下马", "等待下马确认"
                    self.publish(io, line)
                    return
                # 到点后重读，防止赶路时被别人抢先开挖。
                state, collecting, mine = io.observe(self.target, frame)
                if state == "other":
                    self.skip(io, "刚被他人占用，跳过", "occupied")
                elif (not collecting
                      and mine_neighborhood_state(frame, mine or self.target, now) == "blocked"):
                    self.skip(io, "靠近后发现矿旁有其他玩家，跳过", "occupied")
                elif state == "free" and not collecting and mine:
                    # 点击可能超时：先标记已尝试，后续只观察、不重复发请求。
                    self.request_at, self.harvest_before = now, frame["harvest"]
                    self.request_mine = dict(mine)
                    self.confirm_at, self.confirm_attempted = None, True
                    self.saw_collecting = False
                    self.collection_ended_at = None
                    response = io.start(frame, mine)
                    if response.get("panel_ready") is True:
                        self.interaction_wait_since = None
                        self.confirm_attempted = False
                        self.stage, self.message = "等待采集", "复用当前矿物窗口，准备挖掘"
                    elif response.get("dispatched") is False:
                        reason = response.get("reason") or "交互前矿物状态已变化"
                        if response.get("pending") is True:
                            # 这里只允许重读：桥接已明确没有派发交互，不是超时猜测。
                            self.request_at, self.request_mine = None, None
                            if self.interaction_wait_since is None:
                                self.interaction_wait_since = now
                            if now - self.interaction_wait_since >= 3.0:
                                selected = response.get("nearby_target_id")
                                self.stop(f"附近采集目标未匹配，已停止巡矿：目标={mine['unit_id']}，客户端选中={selected}")
                            else:
                                self.stage, self.message = "等待交互", "停步等待客户端选中当前矿物"
                        elif response.get("occupied") in (True, 1):
                            self.skip(io, f"采矿点击未派发：{reason}，本轮跳过", "occupied")
                        else:
                            self.request_at = None
                            self.stop(f"采矿点击未派发，已停止巡矿：{reason}")
                    else:
                        self.interaction_wait_since = None
                        self.confirm_attempted = response.get("dispatched") is not True
                        self.stage = "等待采集"
                        self.message = ("已触发附近采集，等待采集状态确认" if response.get("dispatched") is True
                                        else "交互执行结果不明确，只观察采集状态，不重复触发")
        self.publish(io, line)
