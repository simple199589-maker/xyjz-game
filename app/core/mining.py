"""野矿状态机。游戏读写由适配器承担，状态可离线验证。"""
import math
from dataclasses import dataclass, field

from tools.line_switch import LineSwitch
from tools.mining_catalog import validate_settings
from tools.scene_search import SEARCH_LOOKAHEAD, SceneSearch

# 只在近处复查历史点；远处尚未加载的单位不能据此判空。
EMPTY_CHECK_DISTANCE = 8.0
EMPTY_CONFIRM_SECONDS = 0.6
INCOMPLETE_WAIT_SECONDS = 3.0
POINT_REFRESH_SECONDS = 1.0


def distance(a, b):
    return math.hypot(a[0] - b[0], a[2] - b[2])


@dataclass
class MiningRun:
    map_id: int
    names: tuple[str, ...]
    line_auto: bool = False
    interval_min: float = 120.0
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
    incomplete_since: float | None = None
    search: SceneSearch = field(default_factory=SceneSearch)
    loaded_searches: dict = field(default_factory=dict)
    known_points: list | None = None
    points_refresh_at: float = 0.0
    _last_status: tuple | None = None

    def __post_init__(self):
        settings = validate_settings(self.names, self.line_auto, self.interval_min)
        self.names = settings["names"]
        self.interval_min = settings["interval_min"]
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

    def skip(self, io, reason, counter=None, *, halt=True):
        if self.target:
            self.visited.add(self.target["key"])
        if counter:
            self.counters[counter] += 1
        if halt:
            io.halt()
        # 提前换点时保留当前移动到下次决策；新目标会替换路线，整轮结束会停步。
        self.target, self.request_at = None, None
        self.saw_collecting = False
        self.collection_ended_at = None
        self.empty_since = self.empty_observed_at = self.unknown_since = None
        self.incomplete_since = None
        self.search.reset()
        self.stage, self.message = "选点", reason

    def wait_unknown(self, io, frame, now):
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
            self.target, self.request_at = None, None
            self.visited.clear()
            self.saw_collecting = False
            self.wait_until = 0.0
            self.empty_since = self.empty_observed_at = self.unknown_since = None
            self.incomplete_since = None
            self.search.reset()
            self.loaded_searches.clear()
            self.known_points = None
            self.points_refresh_at = 0.0
        self.scene, self.last_line = frame["scene"], line
        if not frame["alive"]:
            io.invalidate_route()
            self.suspended = True
            self.stage, self.message = "等待复活", "角色死亡，等待已开启的复活保障"
            self.publish(io, line)
            return
        if frame.get("guard"):
            io.halt()
            self.suspended = True
            self.stage, self.message = "暂停", frame["guard"]
            self.publish(io, line)
            return
        if io.counter(frame, now):
            io.invalidate_route()
            self.suspended = True
            self.stage, self.message = "反击", "暂停采矿，处理当前攻击者"
            self.publish(io, line)
            return
        if self.suspended:
            self.suspended = False
            self.skip(io, "恢复巡矿，重新检查矿点")
        result = self.line_switch.check(now, line, io.log)
        if result == "confirmed":
            self.visited.clear()
            self.loaded_searches.clear()
            self.known_points = None
            self.points_refresh_at = 0.0
            self.target, self.request_at = None, None
            self.wait_until = 0.0
            io.invalidate_route()
            self.next_line_at = now + self.interval_min * 60
        state, collecting, mine = io.observe(self.target, frame)
        if state == "unknown":
            self.wait_unknown(io, frame, now)
            self.publish(io, line)
            return
        self.unknown_since = None
        if self.request_at is not None:
            self.saw_collecting |= state == "self"
            if collecting:
                self.stage, self.message = "采集中", "等待客户端采集结束"
            elif self.saw_collecting:
                confirmed = frame["harvest"] > self.harvest_before
                if self.collection_ended_at is None:
                    self.collection_ended_at = now
                if confirmed or now - self.collection_ended_at >= 3.0:
                    self.skip(io, "采集完成，前往下一点" if confirmed else "采集结束，未确认矿物入包", "completed" if confirmed else None)
                else:
                    self.stage, self.message = "确认入包", "采集已结束，等待矿物入包确认"
            elif state == "other":
                self.skip(io, "矿点已被他人占用，跳过", "occupied")
            elif now - self.request_at >= 10:
                self.skip(io, "采集未开始，跳过本点（不重复点击）")
            else:
                self.stage, self.message = "等待采集", "已点击矿物，等待采集状态确认"
            # 采集状态有进展可持续等候；单次最长两分钟，异常时暂停而不抢移动。
            if self.request_at is not None and now - self.request_at >= 120:
                self.stop("采集超过两分钟未结束，请检查客户端后重新启动")
            self.publish(io, line)
            return
        if collecting:
            self.stage, self.message = "采集中", "等待现有采集结束，不移动、不重复点击"
            self.publish(io, line)
            return
        if self.line_auto and not self.next_line_at:
            self.next_line_at = now + self.interval_min * 60
        if self.line_switch.target or (self.line_auto and (now >= self.next_line_at or self.line_switch.retry_at)):
            io.halt()
            if not self.line_switch.target and now >= self.line_switch.retry_at:
                io.switch(self.line_switch, now, line)
            self.stage, self.message = "换线", "等待切线及线路回读确认"
            self.publish(io, line)
            return
        if frame["bag_free"] <= 0:
            io.halt()
            self.stage, self.message = "背包满", "等待出售保障腾出空间；未腾出前暂停采集"
            self.publish(io, line)
            return
        all_visible = io.visible_points(frame)
        visible = [p for p in all_visible if not self.was_visited(p)]
        # 导航点只提供候选位置。场景已加载时，连续完整快照中仍未出现的
        # 历史点可提前判空，避免走到一个空点后又折返去另一个同样空的点。
        if self.known_points is None or now >= self.points_refresh_at:
            self.known_points = io.points(self.map_id, self.names)
            self.points_refresh_at = now + POINT_REFRESH_SECONDS
        points = self.known_points
        visible_points = all_visible
        visible_keys = {p["key"] for p in visible_points}
        player_xz = (frame["position"][0], frame["position"][2])
        for point in points:
            if self.was_visited(point):
                continue
            tracker = self.loaded_searches.setdefault(point["key"], SceneSearch())
            point_xz = (point["position"][0], point["position"][2])
            is_live = (point["key"] in visible_keys or any(
                p["name"] == point["name"] and distance(p["position"], point["position"]) <= 3.0
                for p in visible_points))
            if math.dist(player_xz, point_xz) > SEARCH_LOOKAHEAD:
                tracker.reset()
            elif tracker.missing((self.map_id, line, point["key"]), [point_xz],
                                 player_xz, frame.get("snapshot"), now, present=is_live):
                self.visited.add(point["key"])
                self.counters["empty"] += 1
                if (self.target and self.target["name"] == point["name"]
                        and distance(self.target["position"], point["position"]) <= 3.0):
                    # 保留当前路线方向供下一目标排序，派发新路线时再替换。
                    self.target, self.request_at = None, None
        known_keys = {p["key"] for p in points}
        self.loaded_searches = {key: tracker for key, tracker in self.loaded_searches.items()
                                if key in known_keys}
        if visible:
            self.wait_until = 0.0
        if now < self.wait_until:
            self.stage, self.message = "等待", "本轮已巡完，等待 30 秒再巡"
            self.publish(io, line)
            return
        if self.wait_until:
            self.wait_until = 0.0
            self.visited.clear()
            self.loaded_searches.clear()
            self.known_points = None
            self.points_refresh_at = 0.0
        # 历史点尚未见矿时，随场景加载立即接管真实矿；已有真实目标不来回改向。
        if visible and (not self.target or not mine):
            nearest = min(visible, key=lambda p: distance(p["position"], frame["position"]))
            if not self.target or distance(nearest["position"], self.target["position"]) > 3.0 or nearest["name"] != self.target["name"]:
                self.target = nearest
                self.search.reset()
                self.empty_since = self.empty_observed_at = None
                self.incomplete_since = None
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
            heading = None
            if route:
                waypoint = route.get("waypoint")
                if waypoint:
                    heading = (waypoint[0] - frame["position"][0],
                               waypoint[1] - frame["position"][2])
            def target_score(point):
                d = distance(point["position"], frame["position"])
                if not heading or math.hypot(*heading) < 0.1 or d < 0.1:
                    return d
                hlen = math.hypot(*heading)
                v = (point["position"][0] - frame["position"][0],
                     point["position"][2] - frame["position"][2])
                cosine = (heading[0] * v[0] + heading[1] * v[1]) / (hlen * d)
                # 轻度偏好当前行进方向；若前方没有候选，仍会返回最近的后方点。
                return d + (12.0 if cosine < -0.25 else 0.0)
            self.target = min(available, key=target_score)
            self.empty_since = self.empty_observed_at = None
            self.incomplete_since = None
            self.search.reset()
            io.invalidate_route()
            state, collecting, mine = io.observe(self.target, frame)
        if state == "other":
            self.skip(io, "有人正在采矿，直接去下一点", "occupied")
        elif state == "unknown":
            self.wait_unknown(io, frame, now)
        else:
            target_pos = mine["position"] if mine else self.target["position"]
            target_distance = distance(frame["position"], target_pos)
            empty_ahead = self.search.missing(
                (self.map_id, line, self.target["key"]), [(target_pos[0], target_pos[2])],
                (frame["position"][0], frame["position"][2]), frame.get("snapshot"), now, present=bool(mine))
            if empty_ahead:
                self.skip(io, "行进中连续确认矿点未刷新，转向下一点", "empty", halt=False)
            elif not mine and target_distance <= EMPTY_CHECK_DISTANCE:
                io.halt()
                snapshot = frame.get("snapshot")
                observed_at = (getattr(snapshot, "observed_at", 0.0) if snapshot is not None
                               else frame.get("observed_at", now))
                if snapshot is not None and (not getattr(snapshot, "observation_complete", False)
                                            or not math.isfinite(observed_at) or observed_at <= 0
                                            or abs(now - observed_at) > 1.0):
                    self.empty_since = self.empty_observed_at = None
                    if self.incomplete_since is None:
                        self.incomplete_since = now
                    if now - self.incomplete_since >= INCOMPLETE_WAIT_SECONDS:
                        self.skip(io, "矿点持续无法确认，本轮暂时跳过，下轮重查（不计空点）")
                    else:
                        detail = getattr(snapshot, "note", "") or "等待新快照"
                        self.stage, self.message = "查点", f"场景快照待确认：{detail}"
                    self.publish(io, line)
                    return
                self.incomplete_since = None
                if self.empty_since is None:
                    self.empty_since, self.empty_observed_at = now, observed_at
                if now - self.empty_since >= EMPTY_CONFIRM_SECONDS and observed_at > self.empty_observed_at:
                    self.skip(io, "近处连续确认矿点未刷新，本轮跳过", "empty")
                else:
                    self.stage, self.message = "查点", "历史点附近未见矿物，等待场景再次确认"
            elif target_distance > 2.5:
                self.incomplete_since = None
                self.empty_since = self.empty_observed_at = None
                self.stage, self.message = "赶路", f"前往 {self.target['name']} 矿点"
                if io.move(frame, target_pos, now) == "failed":
                    self.skip(io, "寻路失败，本轮跳过", "path_failed")
            else:
                self.incomplete_since = None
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
                elif state == "free" and not collecting and mine:
                    # 点击可能超时：先标记已尝试，后续只观察、不重复发请求。
                    self.request_at, self.harvest_before = now, frame["harvest"]
                    self.saw_collecting = False
                    self.collection_ended_at = None
                    response = io.start(frame, mine)
                    if response.get("dispatched") is False:
                        self.skip(io, "点击前矿物状态已变化，本轮跳过", "occupied" if response.get("occupied") in (True, 1) else None)
                    else:
                        self.stage, self.message = "等待采集", "已点击矿物，等待采集状态确认"
        self.publish(io, line)
