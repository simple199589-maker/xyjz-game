"""野矿与会话的适配：沿用客户端寻路、坐骑、反击和共享保障。"""
import math

from app.core.session import (SessionPhase, FARM_MOUNT_TICK_INTERVAL,
                              FARM_MOUNT_WANDER_DISTANCE)
from tools.live_combat import parsed_entities
from tools.mail_object_reader import _read, _read_i64, _read_ptr
from tools.mining_catalog import mineral_categories, mineral_route
from tools.mining_runtime import MiningReader
from tools.task_mount import FarmMount


class SessionMiningIO:
    def __init__(self, host):
        self.host = host
        self.reader = MiningReader(host._pm, host._bridge)
        self.run = None
        self.route = None
        self.motion_active = False
        self.replans = 0
        self.recovery_origin = None
        self.bag_at = 0.0
        self.bag = None
        self.bag_scene = 0
        self.categories = mineral_categories()
        self.by_config = {cid: name for name, ids in self.categories.items() for cid in ids}
        self.mount = FarmMount(host._pm, host._bridge, host._stop, self.log)
        self.mount_at = 0.0
        self.was_countering = False

    def allowed(self):
        if not self.may_dispatch():
            raise RuntimeError("野矿已停止，不再派发动作")

    def may_dispatch(self):
        return bool(not self.host._stop.is_set() and self.run and self.run.active
                    and self.host._mining is self.run)

    def publish(self, data):
        self.host._emit("mining", data)
        point = data.get("target")
        target = f"，目标={point['name']}@{point['position']}" if point else ""
        self.log(f"{data['stage']}：{data['message']}（{data.get('line') or '?'} 线）{target}")

    def log(self, message):
        self.host._log("野矿", message)

    def frame(self, now):
        h = self.host
        if h._phase != SessionPhase.READY or h._position is None:
            return None
        snapshot = h._read_farm_snapshot()
        if snapshot is None:
            return None
        scene = snapshot.scene_address
        context = h._read_map_component_cheap(h._pm, scene)
        if not context or not context.get("map_id"):
            return None
        hero = _read_ptr(h._pm, scene + 104)
        hero_id = _read_i64(h._pm, hero + 16)
        dead = _read(h._pm, hero + 127, 1)
        if not hero_id or dead not in (b"\x00", b"\x01"):
            return None
        h._record_death_state(scene, hero, dead)
        # 切图/死亡先交状态机处理，不让背包读取阻止停机或复活。
        bag_free, harvest = self.bag or (0, 0)
        if dead == b"\x00" and (self.run is None or int(context["map_id"]) == self.run.map_id):
            if now >= self.bag_at or scene != self.bag_scene:
                self.bag = self.reader.bag_state(scene)
                self.bag_at, self.bag_scene = now + 1.0, scene
                bag_free, harvest = self.bag
        guard = ""
        if h._navigation_lock_owner(h.pid):
            guard = "其他导航正在运行，野矿暂停"
        if h._watch_guard_mode in ("near", "question"):
            guard = "监测保护生效，野矿暂停"
        return dict(scene=scene, hero=hero, hero_id=hero_id, position=h._position,
                    map_id=int(context["map_id"]), line=int(context.get("line") or 0),
                    alive=dead == b"\x00", bag_free=bag_free, harvest=harvest,
                    snapshot=snapshot, guard=guard, observed_at=snapshot.observed_at)

    def observe(self, point, frame):
        mine = None
        if point:
            candidates = []
            for row, fields in parsed_entities(frame["snapshot"].entities):
                if fields.get("config_type") != 6 or fields.get("is_dead") or fields.get("is_disposed"):
                    continue
                name = self.by_config.get(int(fields.get("config_id") or 0), row.get("name"))
                position = fields.get("position")
                if name == point["name"] and position and math.dist(position, point["position"]) <= 3.0:
                    candidates.append(fields)
            if candidates:
                mine = min(candidates, key=lambda m: math.dist(m["position"], point["position"]))
        state, collecting = self.reader.status(frame["scene"], frame["hero"], mine)
        frame["observation_error"] = getattr(self.reader, "last_error", "")
        return state, collecting, mine

    def points(self, map_id, names):
        return mineral_route(map_id, names)

    def visible_points(self, frame):
        points = []
        for row, fields in parsed_entities(frame["snapshot"].entities):
            name = self.by_config.get(int(fields.get("config_id") or 0))
            position = fields.get("position")
            if (fields.get("config_type") == 6 and name in self.run.names and position
                    and not fields.get("is_dead") and not fields.get("is_disposed")):
                points.append(dict(name=name, config_id=fields["config_id"], position=position,
                                   key=(name, *position)))
        return points

    def invalidate_route(self):
        # 丢弃路径缓存不会撤销客户端正在执行的移动；后续暂停/采集仍须停步。
        self.motion_active = bool(self.route) or getattr(self, "motion_active", False)
        self.route = None
        self.replans = 0
        self.recovery_origin = None

    def halt(self, *, force=False):
        self.invalidate_route()
        if (not self.motion_active and not force) or self.host._stop.is_set():
            return
        if not force:
            self.allowed()
        h = self.host
        # 外部导航已经接管时，不发送停止指令干扰它。
        if h._navigation_lock_owner(h.pid) or not h._position:
            return
        from tools.live_pathing import resolve_move_manager
        h._bridge.hero_start_move_by_point(manager_address=resolve_move_manager(h._pm, h._bridge, h._scene_address),
                                           target=h._position, timeout=1.5)
        self.motion_active = False

    def counter(self, frame, now):
        self.allowed()
        h = self.host
        attack_range = h._farm_attack_distance(h._pm, h._bridge, frame["scene"], frame["hero"])
        h._farm_mount = self.mount
        result = h._counter_attack_tick(h._pm, h._bridge, frame["snapshot"], now,
                                       attack_range, "远程" if attack_range > 3 else "近战",
                                       frame["hero"], frame["position"], travelling=bool(self.route))
        if result:
            self.route = None
            self.mount.pending = None
        elif self.was_countering:
            self.allowed()
            h._bridge.pause_auto_attack(scene_address=frame["scene"])
        self.was_countering = bool(result)
        return result

    def dismount(self, frame, now):
        self.allowed()
        return self.mount.ensure_dismounted(frame["scene"], frame["hero"], now)

    def start(self, frame, mine):
        self.allowed()
        result = self.reader.start(frame["scene"], frame["hero"], mine, may_dispatch=self.may_dispatch)
        signature = (frame['scene'], mine['unit_id'], result.get('nearby_target_id'), result.get('reason'))
        if not result.get('pending') or signature != getattr(self, '_pending_mining_interaction', None):
            self.log(f"采矿交互回执：矿物ID={mine['unit_id']}，结果={result}")
        self._pending_mining_interaction = signature if result.get('pending') else None
        return result

    def confirm(self, frame, mine):
        self.allowed()
        result = self.reader.confirm(frame["scene"], mine, may_dispatch=self.may_dispatch)
        if not result.get("pending"):
            self.log(f"采矿弹窗回执：矿物ID={mine['unit_id']}，结果={result}")
        return result

    def switch(self, state, now, line):
        def send(target):
            self.allowed()
            self.host.switch_line(target, may_dispatch=lambda: (
                not self.host._stop.is_set() and self.run.active and self.host._mining is self.run))
        if self.host._farm_death_active or (self.host._farm_revive_at and now - self.host._farm_revive_at < 5):
            return
        state.start(now, line, send, self.log)

    def move(self, frame, target, now):
        self.allowed()
        from tools.live_pathing import step_move_toward, resolve_move_manager, move_command_accepted, reset_scene_cache
        h, player, scene, hero = self.host, frame["position"], frame["scene"], frame["hero"]
        remaining = math.hypot(target[0] - player[0], target[2] - player[2])
        if self.mount.pending:
            self.mount.tick(scene, hero, now)
            if self.mount.pending:
                # 旧的客户端移动命令仍会持续执行；停止一次以免走动打断上马读条。
                self.halt(force=True)
                return "moving"
        elif remaining > FARM_MOUNT_WANDER_DISTANCE and now >= self.mount_at:
            self.mount_at = now + FARM_MOUNT_TICK_INTERVAL
            self.mount.tick(scene, hero, now)
            if self.mount.pending:
                self.halt(force=True)
                return "moving"
        state = self.route
        current = (player[0], player[2])
        goal = (target[0], target[2])
        resume_goal = False
        reached_waypoint = None
        if state:
            moved = math.hypot(player[0] - state["last_position"][0], player[2] - state["last_position"][1])
            if moved >= 0.3:
                state.update(last_position=(player[0], player[2]), progress_at=now)
                # 小幅脱困可刷新位移计时，但不能把同一障碍的失败计数清零。
                if (not state.get("recovery") and self.recovery_origin is not None
                        and math.dist(current, self.recovery_origin) >= 5.0):
                    self.replans = 0
                    self.recovery_origin = None
            waypoint = state["waypoint"]
            arrival = h._farm_route_arrival_distance(state, player=player)
            advance = (0.65 if state.get("recovery") else
                       h._farm_route_handoff_distance(state, player, arrival))
            if remaining <= 4.0 and not state.get('remaining_waypoints') and not state.get('recovery'):
                # 最后一步不能沿用高速赶路的提前接续距离，否则尚未贴近就反复重算。
                advance = min(advance, 0.6)
            reached = math.hypot(player[0] - waypoint[0], player[2] - waypoint[1]) <= advance
            if not reached and now - state["progress_at"] > 2.5:
                self.route = None
                self.replans += 1
                if self.recovery_origin is None:
                    self.recovery_origin = current
                self.log(f"寻路停滞，重新规划 {self.replans}/3：角色={player}，路点={waypoint}，目标={target}")
                reset_scene_cache(h._pm, scene)
                if self.replans >= 3:
                    return "failed"
            elif not reached:
                return "moving"
            else:
                following, corner = h._farm_take_route_waypoint(state, player)
                if following:
                    self.allowed()
                    response = h._bridge.hero_start_move_by_point(
                        manager_address=resolve_move_manager(h._pm, h._bridge, scene), target=following, timeout=2)
                    if not move_command_accepted(response):
                        self.route = None
                    else:
                        self.motion_active = True
                        state.update(waypoint=(following[0], following[2]), waypoint_is_corner=corner,
                                     last_position=(player[0], player[2]), progress_at=now)
                        return "moving"
                else:
                    resume_goal = True
                    reached_waypoint = waypoint
                    self.route = None
        self.allowed()
        detour = self.replans > 0 and not resume_goal
        from app.core.mining import MINING_STOP_DISTANCE
        close_step = 1.5 if remaining <= 4.0 and abs(target[1] - player[1]) <= 1.0 else 0.0
        result = step_move_toward(h._pm, h._bridge, scene, hero, player, goal,
                                 stop_distance=MINING_STOP_DISTANCE, require_path=True, preserve_turns=True,
                                 unstick=close_step,
                                 continuous=True, cache_turns=True, route_to_goal=True,
                                 reached_waypoint=reached_waypoint,
                                 move_speed=h._speed, wall_clearance_map=self.run.map_id,
                                 may_dispatch=self.may_dispatch,
                                 recovery_search=self.replans > 0,
                                 detour_side=(1 if self.replans % 2 else -1) if detour else 0)
        if not result.get("moved"):
            if result.get("reason") == "already-there":
                return "moving"
            self.replans += 1
            if self.recovery_origin is None:
                self.recovery_origin = current
            self.log(f"寻路未推进 {self.replans}/3：{result.get('reason')}，角色={player}，目标={target}")
            return "failed" if self.replans >= 3 else "moving"
        waypoint = result.get("waypoint")
        self.motion_active = True
        if waypoint:
            self.route = dict(waypoint=(waypoint[0], waypoint[2]),
                              waypoint_is_corner=bool(result.get("waypoint_is_corner")),
                              remaining_waypoints=list(result.get("remaining_waypoints") or []),
                              remaining_corners=list(result.get("remaining_corners") or []),
                              last_position=current, progress_at=now, recovery=detour)
        return "moving"
